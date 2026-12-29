export type FlowValueType = 'constant' | 'ref' | 'template';

export interface IFlowValue {
  type: string;
  content?: unknown;
}

export interface IRNode {
  id: string;
  type: string;
  config: Record<string, unknown>;
  output_schema?: Record<string, unknown>;
  ui?: Record<string, unknown>;
}

export interface IREdge {
  id: string;
  source: string;
  target: string;
  source_handle?: string;
  target_handle?: string;
}

export interface WorkflowIR {
  schema_version: string;
  workflow_id: string;
  title: string;
  description?: string;
  input_schema: Record<string, unknown>;
  output_schema: Record<string, unknown>;
  nodes: IRNode[];
  edges: IREdge[];
  limits?: Record<string, unknown>;
  ui?: {
    positions?: Record<string, { x: number; y: number }>;
    [key: string]: unknown;
  };
}

export interface ConditionRule {
  left: IFlowValue;
  op: string;
  right?: IFlowValue;
}

export interface ConditionBranch {
  handle: string;
  label?: string;
  combinator?: 'and' | 'or';
  conditions: ConditionRule[];
}

export type NodeRunStatus = 'pending' | 'running' | 'succeeded' | 'failed' | 'waiting' | 'cancelled';

export interface NodeRunState {
  status: NodeRunStatus;
  output?: unknown;
  error?: string;
  duration_ms?: number;
  interrupt_id?: string;
}

export type ApprovalDecision = 'approve' | 'reject';

export interface ApprovalNodeConfig {
  title: string;
  approver_role: string;
  payload_fields: string[];
  allowed_decisions?: ApprovalDecision[];
  timeout_hours?: number;
}

export interface SubgraphNodeConfig {
  title?: string;
  target_workflow_id: string;
  target_version: number;
  input_mapping: Record<string, IFlowValue>;
}

export interface ApprovalInterrupt {
  interrupt_id: string;
  run_id: string;
  node_id: string;
  title: string;
  approver_role: string;
  payload: Record<string, unknown>;
  status: string;
  decision?: string | null;
  comment?: string | null;
  request_id?: string | null;
  kind?: string;
  created_by?: string | null;
  resolved_by?: string | null;
  created_at?: string;
  resolved_at?: string | null;
  subgraph_node_id?: string | null;
  inner_node_id?: string | null;
  subgraph_workflow_id?: string | null;
  subgraph_version?: number | null;
  subgraph_node_path?: string[] | null;
}

export interface MeInfo {
  user_id: string;
  roles: string[];
  permissions: string[];
}

export interface DraftRecord {
  workflow_id: string;
  title: string;
  draft_ir: WorkflowIR;
  revision: number;
  updated_at?: string;
  updated_by?: string;
}

export interface WorkflowVersion {
  workflow_id: string;
  version: number;
  version_label?: string;
  title?: string;
  ir_snapshot: WorkflowIR;
  ir_sha256: string;
  published_by: string;
  published_at: string;
  change_note?: string | null;
  validation_report?: ValidationReport | null;
  deprecated: boolean;
  idempotent?: boolean;
}

export interface ModuleItem {
  module_id: string;
  workflow_id: string;
  title: string;
  version: number;
  version_label?: string;
  mode: 'workflow';
  input_schema: Record<string, unknown>;
  ui_schema?: Record<string, unknown>;
  ir_sha256?: string;
  acl?: Record<string, unknown>;
}

export interface RunEventEnvelope {
  seq: number;
  run_id: string;
  ts: string;
  type: string;
  data: Record<string, unknown>;
}

export interface ValidationIssue {
  code: string;
  severity: string;
  node_id?: string | null;
  field_path?: string | null;
  message_zh: string;
  suggestion_zh?: string;
}

export interface ValidationReport {
  valid: boolean;
  issues: ValidationIssue[];
  ir_sha256?: string;
  variable_catalog?: Record<string, VariableOption[]>;
}

export interface VariableOption {
  node_id: string;
  node_title: string;
  field: string;
  type: string;
  label: string;
}
