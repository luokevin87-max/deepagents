import { DEFAULT_API_BASE } from '../api/workflow-api';
import { platformRequest } from './api-client';
import type { AgentApprovalItem, ChatRunInfo } from './types';

const APPROVALS_PREFIX = '/api/v1/agent-approvals';
const RUNTIME_PREFIX = '/api/v1/agent-runtime';

export interface AgentApprovalView extends AgentApprovalItem {
  action_summaries?: Array<{ name: string; args?: Record<string, unknown>; description?: string }>;
  allowed_decisions?: Array<string[]> | string[];
}

export interface ListAgentApprovalsParams {
  status?: string;
  agent_id?: string;
  approver_role?: string;
  run_id?: string;
  thread_id?: string;
}

export interface DecideAgentApprovalBody {
  request_id: string;
  decisions: Array<Record<string, unknown>>;
  comment?: string;
  other_decisions?: Record<string, Array<Record<string, unknown>>>;
}

export interface DecideAgentApprovalResult {
  run_id: string;
  lg_interrupt_id?: string;
  status?: string;
  request_id?: string;
  idempotent?: boolean;
  approval?: AgentApprovalView;
}

export async function listAgentApprovals(
  params: ListAgentApprovalsParams = {},
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentApprovalView[]> {
  const res = await platformRequest<{ approvals?: AgentApprovalView[] }>(
    apiBase,
    APPROVALS_PREFIX,
    {
      query: {
        status: params.status,
        agent_id: params.agent_id,
        approver_role: params.approver_role,
        run_id: params.run_id,
        thread_id: params.thread_id,
      },
    },
    authFetch,
  );
  return Array.isArray(res?.approvals) ? res.approvals : [];
}

export async function getAgentApproval(
  lgInterruptId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentApprovalView> {
  return platformRequest<AgentApprovalView>(
    apiBase,
    `${APPROVALS_PREFIX}/${encodeURIComponent(lgInterruptId)}`,
    {},
    authFetch,
  );
}

export async function decideAgentApproval(
  lgInterruptId: string,
  body: DecideAgentApprovalBody,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<DecideAgentApprovalResult> {
  return platformRequest<DecideAgentApprovalResult>(
    apiBase,
    `${APPROVALS_PREFIX}/${encodeURIComponent(lgInterruptId)}/decision`,
    { method: 'POST', body },
    authFetch,
  );
}

export async function listAgentChatRuns(
  params: { thread_id?: string; status?: string; limit?: number } = {},
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ChatRunInfo[]> {
  const res = await platformRequest<{ runs?: ChatRunInfo[] }>(
    apiBase,
    `${RUNTIME_PREFIX}/runs`,
    { query: { thread_id: params.thread_id, status: params.status, limit: params.limit ?? 100 } },
    authFetch,
  );
  return Array.isArray(res?.runs) ? res.runs : [];
}
