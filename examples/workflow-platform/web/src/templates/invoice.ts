import type { WorkflowIR } from '../types/workflow-ir';

/** 首屏内置模板：发票要素提取 → 发票查验 → 结果汇总。 */
export const INVOICE_IR: WorkflowIR = {
  schema_version: '1.0',
  workflow_id: 'invoice_minimal',
  title: '发票要素提取 → 查验 → 汇总',
  description: '演示开始、AI 助手要素提取、工具查验、结果汇总与结束的最小固定工作流。',
  input_schema: {
    type: 'object',
    properties: {
      invoice_no: { type: 'string', title: '发票号码' },
      amount: { type: 'number', title: '发票金额' },
      seller: { type: 'string', title: '销售方名称' },
    },
    required: ['invoice_no', 'amount'],
  },
  output_schema: {
    type: 'object',
    properties: {
      invoice_no: { type: 'string' },
      amount: { type: 'number' },
      verified: { type: 'boolean' },
      risk_level: { type: 'string' },
      summary: { type: 'string' },
    },
  },
  nodes: [
    { id: 'start', type: 'start', config: { title: '开始' } },
    {
      id: 'extract_invoice',
      type: 'agent',
      config: {
        title: '发票要素提取',
        agent_ref: 'invoice_extractor',
        inputs: {
          invoice_no: { type: 'ref', content: ['start', 'invoice_no'] },
          amount: { type: 'ref', content: ['start', 'amount'] },
          seller: { type: 'ref', content: ['start', 'seller'] },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          amount: { type: 'number', title: '发票金额' },
          seller: { type: 'string', title: '销售方' },
        },
      },
    },
    {
      id: 'verify_invoice',
      type: 'tool',
      config: {
        title: '发票查验',
        tool_id: 'invoice_verify',
        tool_version: '1.0.0',
        inputs: {
          invoice_no: { type: 'ref', content: ['extract_invoice', 'invoice_no'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          verified: { type: 'boolean', title: '查验通过' },
          risk_level: { type: 'string', title: '风险等级' },
        },
      },
    },
    {
      id: 'summary',
      type: 'assign',
      config: {
        title: '结果汇总',
        values: {
          invoice_no: { type: 'ref', content: ['verify_invoice', 'invoice_no'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
          verified: { type: 'ref', content: ['verify_invoice', 'verified'] },
          risk_level: { type: 'ref', content: ['verify_invoice', 'risk_level'] },
          summary: {
            type: 'template',
            content: '发票 {{extract_invoice.invoice_no}}（金额 {{extract_invoice.amount}} 元）查验结果：{{verify_invoice.verified}}',
          },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string' },
          amount: { type: 'number' },
          verified: { type: 'boolean' },
          risk_level: { type: 'string' },
          summary: { type: 'string' },
        },
      },
    },
    {
      id: 'end',
      type: 'end',
      config: {
        title: '结束',
        outputs: {
          invoice_no: { type: 'ref', content: ['summary', 'invoice_no'] },
          amount: { type: 'ref', content: ['summary', 'amount'] },
          verified: { type: 'ref', content: ['summary', 'verified'] },
          risk_level: { type: 'ref', content: ['summary', 'risk_level'] },
          summary: { type: 'ref', content: ['summary', 'summary'] },
        },
      },
    },
  ],
  edges: [
    { id: 'edge_start_extract', source: 'start', target: 'extract_invoice' },
    { id: 'edge_extract_verify', source: 'extract_invoice', target: 'verify_invoice' },
    { id: 'edge_verify_summary', source: 'verify_invoice', target: 'summary' },
    { id: 'edge_summary_end', source: 'summary', target: 'end' },
  ],
  limits: { run_timeout_seconds: 300, max_node_executions: 50 },
  ui: {
    positions: {
      start: { x: 40, y: 200 },
      extract_invoice: { x: 300, y: 200 },
      verify_invoice: { x: 580, y: 200 },
      summary: { x: 860, y: 200 },
      end: { x: 1140, y: 200 },
    },
  },
};

export const DEFAULT_RUN_INPUT_TEXT: Record<string, string> = {
  invoice_no: 'INV-2026-001',
  amount: '1280',
  seller: '示例科技有限公司',
};

/** 票 13 条件分支模板：与后端 `CONDITION_INVOICE_TEMPLATE_IR` 一致（大额 high / 其他 default）。 */
export const CONDITION_INVOICE_IR: WorkflowIR = {
  schema_version: '1.0',
  workflow_id: 'invoice_condition',
  title: '发票金额分级审核(条件分支)',
  description: '演示条件分支多端口路由:大额走 high 分支重点复核,其余走 default 常规分支;结束节点只引用支配上游字段。',
  input_schema: {
    type: 'object',
    properties: {
      invoice_no: { type: 'string', title: '发票号码' },
      amount: { type: 'number', title: '发票金额' },
      seller: { type: 'string', title: '销售方名称' },
    },
    required: ['invoice_no', 'amount'],
  },
  output_schema: {
    type: 'object',
    properties: {
      invoice_no: { type: 'string' },
      amount: { type: 'number' },
      verified: { type: 'boolean' },
      branch: { type: 'string' },
      summary: { type: 'string' },
    },
  },
  nodes: [
    { id: 'start', type: 'start', config: { title: '开始' } },
    {
      id: 'extract_invoice',
      type: 'agent',
      config: {
        title: '发票要素提取',
        agent_ref: 'invoice_extractor',
        inputs: {
          invoice_no: { type: 'ref', content: ['start', 'invoice_no'] },
          amount: { type: 'ref', content: ['start', 'amount'] },
          seller: { type: 'ref', content: ['start', 'seller'] },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          amount: { type: 'number', title: '发票金额' },
          seller: { type: 'string', title: '销售方' },
        },
      },
    },
    {
      id: 'verify_invoice',
      type: 'tool',
      config: {
        title: '发票查验',
        tool_id: 'invoice_verify',
        tool_version: '1.0.0',
        inputs: {
          invoice_no: { type: 'ref', content: ['extract_invoice', 'invoice_no'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          verified: { type: 'boolean', title: '查验通过' },
          risk_level: { type: 'string', title: '风险等级' },
        },
      },
    },
    {
      id: 'amount_check',
      type: 'condition',
      config: {
        title: '金额分级',
        branches: [
          {
            handle: 'high',
            label: '大额发票(≥5万)',
            combinator: 'and',
            conditions: [
              {
                left: { type: 'ref', content: ['extract_invoice', 'amount'] },
                op: 'gte',
                right: { type: 'constant', content: 50000 },
              },
            ],
          },
        ],
      },
      output_schema: {
        type: 'object',
        properties: { branch: { type: 'string', title: '命中分支' } },
      },
    },
    {
      id: 'high_summary',
      type: 'assign',
      config: {
        title: '大额复核汇总',
        values: {
          invoice_no: { type: 'ref', content: ['verify_invoice', 'invoice_no'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
          verified: { type: 'ref', content: ['verify_invoice', 'verified'] },
          risk_level: { type: 'constant', content: 'high' },
          summary: {
            type: 'template',
            content: '大额发票 {{extract_invoice.invoice_no}}(金额 {{extract_invoice.amount}} 元)进入重点复核',
          },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string' },
          amount: { type: 'number' },
          verified: { type: 'boolean' },
          risk_level: { type: 'string' },
          summary: { type: 'string' },
        },
      },
    },
    {
      id: 'summary',
      type: 'assign',
      config: {
        title: '结果汇总',
        values: {
          invoice_no: { type: 'ref', content: ['verify_invoice', 'invoice_no'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
          verified: { type: 'ref', content: ['verify_invoice', 'verified'] },
          risk_level: { type: 'ref', content: ['verify_invoice', 'risk_level'] },
          summary: {
            type: 'template',
            content: '发票 {{extract_invoice.invoice_no}}(金额 {{extract_invoice.amount}} 元)按常规流程处理',
          },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string' },
          amount: { type: 'number' },
          verified: { type: 'boolean' },
          risk_level: { type: 'string' },
          summary: { type: 'string' },
        },
      },
    },
    {
      id: 'end',
      type: 'end',
      config: {
        title: '结束',
        outputs: {
          invoice_no: { type: 'ref', content: ['extract_invoice', 'invoice_no'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
          verified: { type: 'ref', content: ['verify_invoice', 'verified'] },
          branch: { type: 'ref', content: ['amount_check', 'branch'] },
          summary: {
            type: 'template',
            content: '发票 {{extract_invoice.invoice_no}}({{extract_invoice.amount}} 元)按分支 {{amount_check.branch}} 完成处理',
          },
        },
      },
    },
  ],
  edges: [
    { id: 'edge_start_extract', source: 'start', target: 'extract_invoice' },
    { id: 'edge_extract_verify', source: 'extract_invoice', target: 'verify_invoice' },
    { id: 'edge_verify_check', source: 'verify_invoice', target: 'amount_check' },
    { id: 'edge_check_high', source: 'amount_check', target: 'high_summary', source_handle: 'high' },
    { id: 'edge_check_default', source: 'amount_check', target: 'summary', source_handle: 'default' },
    { id: 'edge_high_end', source: 'high_summary', target: 'end' },
    { id: 'edge_summary_end', source: 'summary', target: 'end' },
  ],
  limits: { run_timeout_seconds: 300, max_node_executions: 50 },
  ui: {
    positions: {
      start: { x: 40, y: 220 },
      extract_invoice: { x: 280, y: 220 },
      verify_invoice: { x: 540, y: 220 },
      amount_check: { x: 800, y: 220 },
      high_summary: { x: 1080, y: 90 },
      summary: { x: 1080, y: 350 },
      end: { x: 1360, y: 220 },
    },
  },
};

/** 票 14 审批模板：与后端 `INVOICE_APPROVAL_TEMPLATE_IR` 一致（workflow_id = invoice_approval）。 */
export const INVOICE_APPROVAL_IR: WorkflowIR = {
  schema_version: '1.0',
  workflow_id: 'invoice_approval',
  title: '发票人工审批(大额财务主管审批)',
  description: '小额免审直达汇总; 大额进入财务主管审批, approve 与 reject 分别进入通过/驳回归结, 禁止驳回回边。',
  input_schema: {
    type: 'object',
    properties: {
      invoice_no: { type: 'string', title: '发票号码' },
      amount: { type: 'number', title: '发票金额' },
      seller: { type: 'string', title: '销售方名称' },
    },
    required: ['invoice_no', 'amount'],
  },
  output_schema: {
    type: 'object',
    properties: {
      invoice_no: { type: 'string' },
      amount: { type: 'number' },
      verified: { type: 'boolean' },
      branch: { type: 'string' },
      decision: { type: 'string' },
    },
  },
  nodes: [
    { id: 'start', type: 'start', config: { title: '开始' } },
    {
      id: 'extract_invoice',
      type: 'agent',
      config: {
        title: '发票要素提取',
        agent_ref: 'invoice_extractor',
        inputs: {
          invoice_no: { type: 'ref', content: ['start', 'invoice_no'] },
          amount: { type: 'ref', content: ['start', 'amount'] },
          seller: { type: 'ref', content: ['start', 'seller'] },
        },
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
    },
    {
      id: 'verify_invoice',
      type: 'tool',
      config: {
        title: '发票查验',
        tool_id: 'invoice_verify',
        tool_version: '1.0.0',
        inputs: {
          invoice_no: { type: 'ref', content: ['extract_invoice', 'invoice_no'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          verified: { type: 'boolean', title: '查验通过' },
          risk_level: { type: 'string', title: '风险等级' },
        },
      },
    },
    {
      id: 'amount_check',
      type: 'condition',
      config: {
        title: '金额分级',
        branches: [
          {
            handle: 'high',
            label: '大额发票(≥5万)',
            combinator: 'and',
            conditions: [
              {
                left: { type: 'ref', content: ['extract_invoice', 'amount'] },
                op: 'gte',
                right: { type: 'constant', content: 50000 },
              },
            ],
          },
        ],
      },
      output_schema: {
        type: 'object',
        properties: { branch: { type: 'string', title: '命中分支' } },
      },
    },
    {
      id: 'finance_approval',
      type: 'approval',
      config: {
        title: '财务主管审批',
        approver_role: 'finance_lead',
        payload_fields: ['invoice_no', 'amount', 'seller', 'verified'],
        allowed_decisions: ['approve', 'reject'],
        timeout_hours: 24,
      },
      output_schema: {
        type: 'object',
        properties: {
          decision: { type: 'string', title: '审批决策' },
          comment: { type: 'string', title: '审批意见' },
        },
      },
    },
    {
      id: 'approved_summary',
      type: 'assign',
      config: {
        title: '审批通过结果',
        values: {
          result: { type: 'constant', content: 'approved' },
          decision: { type: 'ref', content: ['finance_approval', 'decision'] },
          comment: { type: 'ref', content: ['finance_approval', 'comment'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          result: { type: 'string' },
          decision: { type: 'string' },
          comment: { type: 'string' },
          amount: { type: 'number' },
        },
      },
    },
    {
      id: 'rejected_summary',
      type: 'assign',
      config: {
        title: '审批驳回结果',
        values: {
          result: { type: 'constant', content: 'rejected' },
          decision: { type: 'ref', content: ['finance_approval', 'decision'] },
          comment: { type: 'ref', content: ['finance_approval', 'comment'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          result: { type: 'string' },
          decision: { type: 'string' },
          comment: { type: 'string' },
          amount: { type: 'number' },
        },
      },
    },
    {
      id: 'auto_summary',
      type: 'assign',
      config: {
        title: '小额免审结果',
        values: {
          result: { type: 'constant', content: 'auto_approved' },
          decision: { type: 'constant', content: 'approve' },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
        },
      },
      output_schema: {
        type: 'object',
        properties: {
          result: { type: 'string' },
          decision: { type: 'string' },
          amount: { type: 'number' },
        },
      },
    },
    {
      id: 'end',
      type: 'end',
      config: {
        title: '结束',
        outputs: {
          invoice_no: { type: 'ref', content: ['extract_invoice', 'invoice_no'] },
          amount: { type: 'ref', content: ['extract_invoice', 'amount'] },
          verified: { type: 'ref', content: ['verify_invoice', 'verified'] },
          branch: { type: 'ref', content: ['amount_check', 'branch'] },
        },
      },
    },
  ],
  edges: [
    { id: 'edge_start_extract', source: 'start', target: 'extract_invoice' },
    { id: 'edge_extract_verify', source: 'extract_invoice', target: 'verify_invoice' },
    { id: 'edge_verify_check', source: 'verify_invoice', target: 'amount_check' },
    { id: 'edge_check_high', source: 'amount_check', target: 'finance_approval', source_handle: 'high' },
    { id: 'edge_check_default', source: 'amount_check', target: 'auto_summary', source_handle: 'default' },
    { id: 'edge_approval_approve', source: 'finance_approval', target: 'approved_summary', source_handle: 'approve' },
    { id: 'edge_approval_reject', source: 'finance_approval', target: 'rejected_summary', source_handle: 'reject' },
    { id: 'edge_approved_end', source: 'approved_summary', target: 'end' },
    { id: 'edge_rejected_end', source: 'rejected_summary', target: 'end' },
    { id: 'edge_auto_end', source: 'auto_summary', target: 'end' },
  ],
  limits: { run_timeout_seconds: 300, max_node_executions: 50 },
  ui: {
    positions: {
      start: { x: 40, y: 220 },
      extract_invoice: { x: 280, y: 220 },
      verify_invoice: { x: 540, y: 220 },
      amount_check: { x: 800, y: 220 },
      finance_approval: { x: 1060, y: 90 },
      approved_summary: { x: 1340, y: 10 },
      rejected_summary: { x: 1340, y: 180 },
      auto_summary: { x: 1060, y: 360 },
      end: { x: 1620, y: 220 },
    },
  },
};

export const INVOICE_APPROVAL_TEMPLATE_IR = INVOICE_APPROVAL_IR;

/** 票 15：内置并行模板（与后端 PARALLEL_INVOICE_TEMPLATE_IR 一致）。 */
export const PARALLEL_INVOICE_IR: WorkflowIR = {
  "schema_version": "1.0",
  "workflow_id": "invoice_parallel",
  "title": "发票并行审核(税务查验 ∥ 预算核对)",
  "description": "演示 parallel_fork 双分支扇出与 parallel_join 后支配汇合,汇合后汇总各分支独立 node_outputs。",
  "input_schema": {
    "type": "object",
    "properties": {
      "invoice_no": {
        "type": "string",
        "title": "发票号码"
      },
      "amount": {
        "type": "number",
        "title": "发票金额"
      },
      "seller": {
        "type": "string",
        "title": "销售方名称"
      }
    },
    "required": [
      "invoice_no",
      "amount"
    ]
  },
  "output_schema": {
    "type": "object",
    "properties": {
      "invoice_no": {
        "type": "string"
      },
      "verified": {
        "type": "boolean"
      },
      "budget_ok": {
        "type": "boolean"
      },
      "summary": {
        "type": "string"
      }
    }
  },
  "nodes": [
    {
      "id": "start",
      "type": "start",
      "config": {
        "title": "开始"
      }
    },
    {
      "id": "extract_invoice",
      "type": "agent",
      "config": {
        "title": "发票要素提取",
        "agent_ref": "invoice_extractor",
        "inputs": {
          "invoice_no": {
            "type": "ref",
            "content": [
              "start",
              "invoice_no"
            ]
          },
          "amount": {
            "type": "ref",
            "content": [
              "start",
              "amount"
            ]
          },
          "seller": {
            "type": "ref",
            "content": [
              "start",
              "seller"
            ]
          }
        }
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "invoice_no": {
            "type": "string",
            "title": "发票号码"
          },
          "amount": {
            "type": "number",
            "title": "发票金额"
          },
          "seller": {
            "type": "string",
            "title": "销售方"
          },
          "category": {
            "type": "string",
            "title": "费用类别"
          }
        }
      }
    },
    {
      "id": "reviews_fork",
      "type": "parallel_fork",
      "config": {
        "title": "并行审核开始"
      }
    },
    {
      "id": "tax_review",
      "type": "tool",
      "config": {
        "title": "税务真伪查验",
        "tool_id": "invoice_verify",
        "tool_version": "1.0.0",
        "inputs": {
          "invoice_no": {
            "type": "ref",
            "content": [
              "extract_invoice",
              "invoice_no"
            ]
          },
          "amount": {
            "type": "ref",
            "content": [
              "extract_invoice",
              "amount"
            ]
          }
        }
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "invoice_no": {
            "type": "string",
            "title": "发票号码"
          },
          "verified": {
            "type": "boolean",
            "title": "查验通过"
          },
          "risk_level": {
            "type": "string",
            "title": "风险等级"
          }
        }
      }
    },
    {
      "id": "budget_review",
      "type": "assign",
      "config": {
        "title": "预算额度核对",
        "values": {
          "budget_ok": {
            "type": "constant",
            "content": true
          },
          "amount": {
            "type": "ref",
            "content": [
              "extract_invoice",
              "amount"
            ]
          },
          "budget_note": {
            "type": "template",
            "content": "金额 {{extract_invoice.amount}} 元已核对部门预算"
          }
        }
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "budget_ok": {
            "type": "boolean",
            "title": "预算通过"
          },
          "amount": {
            "type": "number",
            "title": "预算金额"
          },
          "budget_note": {
            "type": "string",
            "title": "预算说明"
          }
        }
      }
    },
    {
      "id": "reviews_join",
      "type": "parallel_join",
      "config": {
        "title": "并行审核汇合"
      }
    },
    {
      "id": "summary",
      "type": "assign",
      "config": {
        "title": "并行结果汇总",
        "values": {
          "invoice_no": {
            "type": "ref",
            "content": [
              "extract_invoice",
              "invoice_no"
            ]
          },
          "verified": {
            "type": "ref",
            "content": [
              "tax_review",
              "verified"
            ]
          },
          "budget_ok": {
            "type": "ref",
            "content": [
              "budget_review",
              "budget_ok"
            ]
          },
          "summary": {
            "type": "template",
            "content": "发票 {{extract_invoice.invoice_no}} 查验={{tax_review.verified}} 预算通过={{budget_review.budget_ok}}"
          }
        }
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "invoice_no": {
            "type": "string"
          },
          "verified": {
            "type": "boolean"
          },
          "budget_ok": {
            "type": "boolean"
          },
          "summary": {
            "type": "string"
          }
        }
      }
    },
    {
      "id": "end",
      "type": "end",
      "config": {
        "title": "结束",
        "outputs": {
          "invoice_no": {
            "type": "ref",
            "content": [
              "summary",
              "invoice_no"
            ]
          },
          "verified": {
            "type": "ref",
            "content": [
              "summary",
              "verified"
            ]
          },
          "budget_ok": {
            "type": "ref",
            "content": [
              "summary",
              "budget_ok"
            ]
          },
          "summary": {
            "type": "ref",
            "content": [
              "summary",
              "summary"
            ]
          }
        }
      }
    }
  ],
  "edges": [
    {
      "id": "edge_start_extract",
      "source": "start",
      "target": "extract_invoice"
    },
    {
      "id": "edge_extract_fork",
      "source": "extract_invoice",
      "target": "reviews_fork"
    },
    {
      "id": "edge_fork_tax",
      "source": "reviews_fork",
      "target": "tax_review",
      "source_handle": "branch_1"
    },
    {
      "id": "edge_fork_budget",
      "source": "reviews_fork",
      "target": "budget_review",
      "source_handle": "branch_2"
    },
    {
      "id": "edge_tax_join",
      "source": "tax_review",
      "target": "reviews_join",
      "target_handle": "in_1"
    },
    {
      "id": "edge_budget_join",
      "source": "budget_review",
      "target": "reviews_join",
      "target_handle": "in_2"
    },
    {
      "id": "edge_join_summary",
      "source": "reviews_join",
      "target": "summary"
    },
    {
      "id": "edge_summary_end",
      "source": "summary",
      "target": "end"
    }
  ],
  "limits": {
    "run_timeout_seconds": 300,
    "max_node_executions": 50
  },
  "ui": {
    "positions": {
      "start": {
        "x": 40,
        "y": 220
      },
      "extract_invoice": {
        "x": 280,
        "y": 220
      },
      "reviews_fork": {
        "x": 540,
        "y": 220
      },
      "tax_review": {
        "x": 800,
        "y": 110
      },
      "budget_review": {
        "x": 800,
        "y": 330
      },
      "reviews_join": {
        "x": 1060,
        "y": 220
      },
      "summary": {
        "x": 1320,
        "y": 220
      },
      "end": {
        "x": 1580,
        "y": 220
      }
    }
  }
};

export const PARALLEL_INVOICE_TEMPLATE_IR = PARALLEL_INVOICE_IR;
