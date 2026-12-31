import { DEFAULT_API_BASE } from '../../../api/workflow-api';
import { PlatformApiError, platformRequest } from '../../api-client';
import type { AgentVersion, SubAgentSpec } from '../../types';
import type { DelegationRefSpecMap } from './delegation-types';
import { refSpecKey } from './delegation-topology';

interface VersionListPayload {
  versions?: AgentVersion[];
}

const INACTIVE_VERSION_STATUSES = new Set(['offline', 'deprecated', 'disabled', 'retired']);

function isUsableVersionRow(row: AgentVersion): boolean {
  return !row.deprecated && !INACTIVE_VERSION_STATUSES.has(String(row.status ?? ''));
}

/** List non-deprecated, non-offline published versions for an agent (newest first). */
export async function listPublishedVersionsForAgent(
  agentId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentVersion[]> {
  const cleanId = (agentId || '').trim();
  if (!cleanId) return [];
  const res = await platformRequest<VersionListPayload>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(cleanId)}/versions`,
    {},
    authFetch,
  );
  const rows = Array.isArray(res?.versions) ? res.versions : [];
  return rows
    .filter((v) => v && typeof v.version === 'number' && isUsableVersionRow(v))
    .sort((a, b) => b.version - a.version);
}

/** Fetch one immutable published version row (including frozen `spec`). */
export async function getPublishedVersionRow(
  agentId: string,
  version: number,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentVersion> {
  return platformRequest<AgentVersion>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}/versions/${version}`,
    {},
    authFetch,
  );
}

export interface RefSpecLoadResult {
  refSpecs: DelegationRefSpecMap;
  failedKeys: string[];
  transientError: string | null;
}

/**
 * Preload pinned `AgentSpec` snapshots for all reachable reference members so local
 * cycle / depth / count validation can expand nested member configurations.
 *
 * Missing / inactive versions are omitted (local validation flags them); transient
 * network or server failures are reported separately instead of masquerading as missing.
 */
export async function loadRefSpecsDetailed(
  subagents: SubAgentSpec[],
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<RefSpecLoadResult> {
  const out: DelegationRefSpecMap = {};
  const failedKeys: string[] = [];
  const seen = new Set<string>();
  const queue: SubAgentSpec[][] = [Array.isArray(subagents) ? subagents : []];
  let transientError: string | null = null;

  while (queue.length > 0) {
    const current = queue.shift() ?? [];
    for (const m of current) {
      const refId = m.ref_agent_id;
      const ver = m.ref_agent_version;
      if (!refId || typeof refId !== 'string' || typeof ver !== 'number' || !Number.isInteger(ver) || ver < 1) continue;
      const key = refSpecKey(refId, ver);
      if (seen.has(key)) continue;
      seen.add(key);
      try {
        const row = await getPublishedVersionRow(refId, ver, apiBase, authFetch);
        if (row && row.spec && isUsableVersionRow(row)) {
          out[key] = row.spec;
          if (Array.isArray(row.spec.subagents) && row.spec.subagents.length > 0) {
            queue.push(row.spec.subagents);
          }
        }
      } catch (err: unknown) {
        if (err instanceof PlatformApiError && err.status === 404) {
          continue;
        }
        failedKeys.push(key);
        if (!transientError) {
          transientError = '引用版本信息加载失败，请稍后重试';
        }
      }
    }
  }
  return { refSpecs: out, failedKeys, transientError };
}

/** Backward-compatible wrapper returning only the loaded frozen spec map. */
export async function loadRefSpecsForMembers(
  subagents: SubAgentSpec[],
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<DelegationRefSpecMap> {
  const result = await loadRefSpecsDetailed(subagents, apiBase, authFetch);
  return result.refSpecs;
}
