/** Frozen B0 contract types shared with backend `AgentSpec` and SSE event payloads. */

export interface ToolBinding {
  tool_id: string;
  tool_version: number;
}

export interface SkillBinding {
  skill_id: string;
  skill_version: number;
}

export interface BudgetCeiling {
  max_total_tokens?: number | null;
  max_cost_usd?: number | null;
}

export interface SceneMemorySpec {
  enabled?: boolean;
  suspect_failure_threshold?: number;
  stale_after_runs?: number;
  playbook_format?: 'index' | 'sections';
  enable_distill?: boolean;
  enable_playbook?: boolean;
}

export interface InterruptReviewConfig {
  allowed_decisions: Array<'approve' | 'edit' | 'reject' | 'respond'>;
}

export interface SubAgentSpec {
  name?: string | null;
  description?: string | null;
  system_prompt?: string | null;
  tools?: ToolBinding[] | null;
  skills?: SkillBinding[] | null;
  model?: string | null;
  interrupt_on?: Record<string, boolean | InterruptReviewConfig> | null;
  model_call_run_limit?: number | null;
  tool_call_run_limit?: number | null;
  no_progress_threshold?: number | null;
  ref_agent_id?: string | null;
  ref_agent_version?: number | null;
  alias_name?: string | null;
  mode?: 'isolated';
}

export interface EvalStatus {
  result: string;
  at: string;
  source?: string;
}

export interface AgentSpec {
  agent_id: string;
  runtime_kind?: 'deepagents';
  title: string;
  description?: string;
  domain?: string;
  business_owner?: string;
  tech_owner?: string;
  risk_level?: 'low' | 'medium' | 'high';
  approval_required?: boolean | null;
  eval_status?: EvalStatus | null;
  model: string;
  system_prompt: string;
  tools?: ToolBinding[];
  skills?: SkillBinding[];
  subagents?: SubAgentSpec[];
  memory_enabled?: boolean;
  memory_files?: string[];
  memory_injection_max_lines?: number;
  memory_injection_max_bytes?: number;
  scene_memory?: SceneMemorySpec;
  model_call_run_limit?: number;
  tool_call_run_limit?: number;
  no_progress_threshold?: number;
  budget_ceiling?: BudgetCeiling | null;
  interrupt_on?: Record<string, boolean | InterruptReviewConfig>;
}

export type AgentEventType =
  | 'run.started'
  | 'message.delta'
  | 'message.completed'
  | 'tool.started'
  | 'tool.finished'
  | 'subagent.started'
  | 'subagent.finished'
  | 'memory.usage'
  | 'run.interrupted'
  | 'run.completed'
  | 'run.failed'
  | 'run.cancelled';

export interface RunStartedData {
  run_id: string;
  thread_id: string;
  agent_id: string;
  agent_version: number;
}

export interface MessageDeltaData {
  text: string;
  role: 'main' | 'subagent';
  agent_name: string;
  message_id: string;
}

export interface MessageCompletedData {
  text: string;
  role: 'main' | 'subagent';
  agent_name: string;
  message_id: string;
}

export interface ToolStartedData {
  tool_call_id: string;
  name: string;
  args_redacted: Record<string, unknown>;
}

export interface ToolFinishedData {
  tool_call_id: string;
  name: string;
  status: string;
  summary_redacted: string;
  duration_ms: number;
}

export interface SubagentStartedData {
  subagent_id: string;
  name: string;
  status: string;
  duration_ms?: number;
}

export interface SubagentFinishedData {
  subagent_id: string;
  name: string;
  status: string;
  duration_ms?: number;
}

export interface MemoryUsageData {
  loaded_skills: string[];
  injected_bytes: number;
  read_memory_paths: string[];
  total_tokens?: number;
  cost_usd?: number;
  model_call_run_limit?: number;
  model_calls_used?: number;
  tool_call_run_limit?: number;
  tool_calls_used?: number;
  max_total_tokens?: number;
  max_cost_usd?: number;
}

export interface InterruptItem {
  id: string;
  action_requests: Array<Record<string, unknown>>;
  review_configs: Array<Record<string, unknown>>;
}

export interface RunInterruptedData {
  interrupts: InterruptItem[];
}

export interface RunCompletedData {
  output_summary_redacted: string;
  total_tokens: number;
  cost_usd: number;
  duration_ms: number;
}

export interface RunFailedData {
  error: string;
  error_code?: string;
}

export interface RunCancelledData {
  reason: string;
}

export interface AgentEventEnvelope {
  run_id: string;
  seq: number;
  type: AgentEventType;
  data: Record<string, unknown>;
  ts: string;
}

export type AgentStreamEvent =
  | { type: 'run.started'; data: RunStartedData }
  | { type: 'message.delta'; data: MessageDeltaData }
  | { type: 'message.completed'; data: MessageCompletedData }
  | { type: 'tool.started'; data: ToolStartedData }
  | { type: 'tool.finished'; data: ToolFinishedData }
  | { type: 'subagent.started'; data: SubagentStartedData }
  | { type: 'subagent.finished'; data: SubagentFinishedData }
  | { type: 'memory.usage'; data: MemoryUsageData }
  | { type: 'run.interrupted'; data: RunInterruptedData }
  | { type: 'run.completed'; data: RunCompletedData }
  | { type: 'run.failed'; data: RunFailedData }
  | { type: 'run.cancelled'; data: RunCancelledData };

export interface SpecIssue {
  field: string;
  message_zh: string;
  code: string;
}

export interface GateResult {
  gate: string;
  name_zh: string;
  passed: boolean;
  message_zh: string;
  fixable_action?: string;
}

export interface AgentDraft {
  agent_id: string;
  revision: number;
  spec: AgentSpec;
  spec_sha256: string;
  updated_by?: string;
  created_at?: string;
  updated_at?: string;
}

export interface AgentVersion {
  agent_id: string;
  version: number;
  spec: AgentSpec;
  spec_sha256: string;
  status: string;
  risk_level?: string;
  change_note?: string;
  published_by?: string;
  yaml_commit_sha?: string;
  created_at?: string;
  deprecated?: boolean;
}

export interface AgentSummary {
  agent_id: string;
  title: string;
  domain?: string;
  status: string;
  risk_level?: string;
  model?: string;
  owner?: string;
  business_owner?: string;
  tech_owner?: string;
  draft_revision?: number;
  latest_version?: number;
  tool_count?: number;
  skill_count?: number;
  subagent_count?: number;
}

export interface ToolDefinition {
  tool_id: string;
  version: number;
  kind: string;
  name: string;
  description?: string;
  origin?: string;
  input_schema?: Record<string, unknown>;
  spec?: Record<string, unknown>;
  credential_ref?: string;
  credential_header?: string;
  credential_prefix?: string;
  created_by?: string;
  created_at?: string;
}

export interface SkillPackage {
  skill_id: string;
  version: number;
  name: string;
  description: string;
  files: Record<string, unknown>;
  sha256: string;
  created_by?: string;
  created_at?: string;
}

export interface ThreadInfo {
  thread_id: string;
  agent_id: string;
  agent_version: number;
  user_id?: string;
  scene_id?: string;
  title?: string;
  status: string;
  meta?: Record<string, unknown>;
  created_at?: string;
  updated_at?: string;
}

export interface ChatRunInfo {
  run_id: string;
  thread_id: string;
  agent_id: string;
  agent_version: number;
  status: string;
  request_id: string;
  error?: string;
  total_tokens?: number;
  cost_usd?: number;
  created_at?: string;
  started_at?: string;
  finished_at?: string;
}

export interface AgentApprovalItem {
  lg_interrupt_id: string;
  run_id: string;
  thread_id: string;
  agent_id: string;
  approver_role?: string;
  action_requests: Array<Record<string, unknown>>;
  review_configs: Array<Record<string, unknown>>;
  status: string;
  decisions?: Array<Record<string, unknown>>;
  request_id?: string;
  lease_until?: string;
  resolved_by?: string;
  created_at?: string;
  resolved_at?: string;
}
