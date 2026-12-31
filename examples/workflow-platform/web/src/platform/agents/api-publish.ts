import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { platformRequest } from '../api-client';
import type { AgentSpec, AgentVersion, GateResult } from '../types';

export type { GateResult };

export interface PublishResponse {
  published: boolean;
  all_passed?: boolean;
  pending_approval?: boolean;
  publish_approval_id?: string;
  agent_id?: string;
  version?: number;
  version_number?: number;
  status?: string;
  target_status?: string;
  spec_sha256?: string;
  yaml_commit_sha?: string;
  commit_sha?: string;
  assistant_id?: string;
  idempotent?: boolean;
  gates?: GateResult[];
}

export interface PublishRequestBody {
  target_status: 'staging' | 'production';
  change_note: string;
  approver_comment: string;
  expected_revision?: number;
}

export interface PublishApprovalItem {
  publish_approval_id: string;
  agent_id: string;
  base_revision?: number;
  target_status: string;
  spec: AgentSpec;
  spec_sha256?: string;
  change_note?: string;
  approver_comment?: string;
  status: string;
  version?: number | null;
  requested_by?: string;
  resolved_by?: string;
  created_at?: string;
  resolved_at?: string | null;
}

export interface PublishDecisionResponse {
  ok?: boolean;
  published?: boolean;
  status?: string;
  version?: number | null;
  agent_id?: string;
  publish_approval_id?: string;
  idempotent?: boolean;
}

export async function publishAgent(
  agentId: string,
  body: PublishRequestBody,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<PublishResponse> {
  return platformRequest<PublishResponse>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}/publish`,
    { method: 'POST', body },
    authFetch,
  );
}

export async function listAgentVersions(
  agentId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentVersion[]> {
  const res = await platformRequest<{ versions?: AgentVersion[] }>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}/versions`,
    {},
    authFetch,
  );
  return Array.isArray(res?.versions) ? res.versions : [];
}

export async function getAgentVersion(
  agentId: string,
  version: number,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentVersion> {
  return platformRequest<AgentVersion>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}/versions/${encodeURIComponent(String(version))}`,
    {},
    authFetch,
  );
}

export async function listPublishApprovals(
  params: { status?: string; agent_id?: string } = {},
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<PublishApprovalItem[]> {
  const res = await platformRequest<{ publish_approvals?: PublishApprovalItem[]; approvals?: PublishApprovalItem[] }>(
    apiBase,
    '/api/v1/agent-publish-approvals',
    { query: { status: params.status, agent_id: params.agent_id } },
    authFetch,
  );
  if (Array.isArray(res?.publish_approvals)) return res.publish_approvals;
  return Array.isArray(res?.approvals) ? res.approvals : [];
}

export async function decidePublishApproval(
  publishApprovalId: string,
  body: { decision: 'approve' | 'reject'; request_id: string; comment?: string },
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<PublishDecisionResponse> {
  return platformRequest<PublishDecisionResponse>(
    apiBase,
    `/api/v1/agent-publish-approvals/${encodeURIComponent(publishApprovalId)}/decision`,
    { method: 'POST', body },
    authFetch,
  );
}
