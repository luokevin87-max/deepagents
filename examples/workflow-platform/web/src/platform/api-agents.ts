import { DEFAULT_API_BASE } from '../api/workflow-api';
import { platformRequest } from './api-client';
import type { AgentDraft, AgentSpec, AgentSummary, AgentVersion, SpecIssue } from './types';

export interface AgentListResponse {
  agents: AgentSummary[];
}

export interface AgentDetailResponse extends AgentSummary {
  has_draft?: boolean;
  spec: AgentSpec;
  draft: AgentDraft | null;
  latest_version_info: AgentVersion | null;
}

export interface CreateAgentResponse extends AgentDraft {
  status?: string;
}

export interface SaveDraftResponse extends AgentDraft {
  status?: string;
}

export interface ValidateAgentResponse {
  valid: boolean;
  issues: SpecIssue[];
}

export async function listAgents(
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentListResponse> {
  const res = await platformRequest<AgentListResponse>(apiBase, '/api/v1/agents', {}, authFetch);
  return { agents: Array.isArray(res?.agents) ? res.agents : [] };
}

export async function createAgentDraft(
  spec: AgentSpec,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentDraft> {
  return platformRequest<AgentDraft>(apiBase, '/api/v1/agents', { method: 'POST', body: { spec } }, authFetch);
}

export async function getAgent(
  agentId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentDetailResponse> {
  return platformRequest<AgentDetailResponse>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}`,
    {},
    authFetch,
  );
}

export async function getAgentDraft(
  agentId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentDraft> {
  return platformRequest<AgentDraft>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}/draft`,
    {},
    authFetch,
  );
}

export async function saveAgentDraft(
  agentId: string,
  spec: AgentSpec,
  expectedRevision: number,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentDraft> {
  return platformRequest<AgentDraft>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}/draft`,
    { method: 'PUT', body: { spec, expected_revision: expectedRevision } },
    authFetch,
  );
}

export async function validateAgentSpec(
  agentId: string,
  spec: AgentSpec,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ValidateAgentResponse> {
  return platformRequest<ValidateAgentResponse>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}/validate`,
    { method: 'POST', body: { spec } },
    authFetch,
  );
}
