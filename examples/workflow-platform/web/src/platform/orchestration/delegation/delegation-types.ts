import type { AgentSpec, SubAgentSpec } from '../../types';

/** Keyed by `${ref_agent_id}@${ref_agent_version}` holding frozen AgentSpec snapshots. */
export interface DelegationRefSpecMap {
  [key: string]: AgentSpec;
}

export interface DelegationMemberRow {
  _key: string;
  spec: SubAgentSpec;
}

export type MemberMode = 'inline' | 'ref';

export interface DelegationStarNode {
  index: number;
  id: string;
  name: string;
  kind: MemberMode;
  versionLabel: string;
  toolCount: number;
}
