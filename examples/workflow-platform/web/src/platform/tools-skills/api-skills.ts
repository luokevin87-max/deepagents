import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { platformRequest } from '../api-client';
import type { SkillPackage } from '../types';

export interface SkillListItem extends SkillPackage {
  available_versions?: number[];
}

export async function listSkills(
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<SkillListItem[]> {
  const res = await platformRequest<{ skills: SkillListItem[] }>(
    apiBase,
    '/api/v1/agent-skills',
    {},
    authFetch,
  );
  return Array.isArray(res?.skills) ? res.skills : [];
}

export async function saveSkillPackage(
  skillId: string,
  files: Record<string, string>,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<SkillListItem> {
  return platformRequest<SkillListItem>(
    apiBase,
    '/api/v1/agent-skills',
    { method: 'POST', body: { skill_id: skillId, files } },
    authFetch,
  );
}

export async function getSkill(
  skillId: string,
  version?: number,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<SkillListItem> {
  return platformRequest<SkillListItem>(
    apiBase,
    `/api/v1/agent-skills/${encodeURIComponent(skillId)}`,
    { query: { version } },
    authFetch,
  );
}

export async function listSkillVersions(
  skillId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<SkillListItem[]> {
  const res = await platformRequest<{ versions: SkillListItem[] }>(
    apiBase,
    `/api/v1/agent-skills/${encodeURIComponent(skillId)}/versions`,
    {},
    authFetch,
  );
  return Array.isArray(res?.versions) ? res.versions : [];
}
