import type { AgentSpec, SpecIssue, SubAgentSpec } from '../../types';
import type { DelegationRefSpecMap, DelegationStarNode } from './delegation-types';

export const DELEGATION_MAX_DEPTH = 2;
export const DELEGATION_MAX_MEMBERS = 16;
export const GENERAL_PURPOSE_NAME = 'general-purpose';

const MEMBER_NAME_RE = /^[a-z][a-z0-9_-]{0,63}$/;
const AGENT_ID_RE = /^[a-z][a-z0-9_-]{1,63}$/;

export function refSpecKey(refId: string, version: number): string {
  return `${refId}@${version}`;
}

function isPositiveInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1;
}

function isBlank(value: unknown): value is string | null | undefined {
  return typeof value !== 'string' || value.trim() === '';
}

export function displayMemberName(member: SubAgentSpec): string {
  for (const candidate of [member.alias_name, member.name, member.ref_agent_id]) {
    if (typeof candidate === 'string' && candidate.trim()) return candidate;
  }
  return 'subagent';
}

function issue(field: string, messageZh: string, code: string): SpecIssue {
  return { field, message_zh: messageZh, code };
}

function shapeIssuesForOne(member: SubAgentSpec, index: number): SpecIssue[] {
  const field = `subagents.${index}`;
  const out: SpecIssue[] = [];
  if (member.ref_agent_id !== undefined && member.ref_agent_id !== null) {
    if (isBlank(member.ref_agent_id) || !AGENT_ID_RE.test(String(member.ref_agent_id)) || !isPositiveInt(member.ref_agent_version)) {
      out.push(issue(`${field}.ref_agent_id`, '引用成员 ref_agent_id 格式不合法且必须指定正整数 ref_agent_version', 'subagent_shape_invalid'));
    }
    const inlineVals: unknown[] = [
      member.name,
      member.description,
      member.system_prompt,
      member.tools,
      member.skills,
      member.model,
      member.interrupt_on,
      member.model_call_run_limit,
      member.tool_call_run_limit,
      member.no_progress_threshold,
    ];
    if (inlineVals.some((v) => v !== undefined && v !== null)) {
      out.push(issue(field, '引用成员不可混用内联字段(name/description/system_prompt/tools/skills/model/interrupt_on 或限额字段)', 'subagent_shape_conflict'));
    }
  } else {
    if (member.ref_agent_version !== undefined && member.ref_agent_version !== null) {
      out.push(issue(`${field}.ref_agent_version`, '内联成员不可填写 ref_agent_version', 'subagent_shape_conflict'));
    }
    if (isBlank(member.name) || !MEMBER_NAME_RE.test(String(member.name))) {
      out.push(issue(`${field}.name`, '内联成员 name 必填且须符合标识格式(小写字母开头, 长度 1-64)', 'subagent_name_invalid'));
    }
    if (isBlank(member.description)) {
      out.push(issue(`${field}.description`, '内联成员 description 职责描述不能为空', 'subagent_shape_invalid'));
    }
    if (isBlank(member.system_prompt)) {
      out.push(issue(`${field}.system_prompt`, '内联成员 system_prompt 不能为空', 'subagent_shape_invalid'));
    }
  }
  if (member.alias_name !== undefined && member.alias_name !== null) {
    if (isBlank(member.alias_name) || !MEMBER_NAME_RE.test(String(member.alias_name))) {
      out.push(issue(`${field}.alias_name`, 'alias_name 须非纯空白且格式合法(小写字母开头, 仅含小写字母、数字、下划线或连字符)', 'subagent_alias_invalid'));
    }
  }
  if (member.name === GENERAL_PURPOSE_NAME || member.alias_name === GENERAL_PURPOSE_NAME) {
    out.push(issue(field, 'general-purpose 为平台受控通用子代理保留名称, 用户成员名称或别名不得使用', 'subagent_reserved_name'));
  }
  if (member.mode !== undefined && member.mode !== 'isolated') {
    out.push(issue(`${field}.mode`, "成员运行模式固定为 mode='isolated', 不支持其它模式", 'subagent_mode_invalid'));
  }
  return out;
}

export function checkMemberShapeLocal(subagents: SubAgentSpec[]): SpecIssue[] {
  const out: SpecIssue[] = [];
  subagents.forEach((m, idx) => {
    out.push(...shapeIssuesForOne(m, idx));
  });
  return out;
}

interface WalkParams {
  members: SubAgentSpec[];
  depth: number;
  stackRefs: string[];
  path: string[];
  fieldPrefix: string;
}

/**
 * Local mirror of backend `validate_delegation_topology`:
 * supervisor root is depth 0, direct members depth 1, nested ref `subagents` depth 2;
 * member total <= 16 excludes the depth-0 root and counts reference nodes plus expanded children.
 */
export function validateDelegationLocally(spec: AgentSpec, refSpecs: DelegationRefSpecMap): SpecIssue[] {
  const rootMembers = Array.isArray(spec.subagents) ? spec.subagents : [];
  const issues: SpecIssue[] = [...checkMemberShapeLocal(rootMembers)];
  let totalCount = 0;
  let totalReported = false;

  const walk = (params: WalkParams): void => {
    const { members, depth, stackRefs, path, fieldPrefix } = params;
    const seenNames = new Set<string>();
    members.forEach((member, idx) => {
      const label = displayMemberName(member);
      const field = `${fieldPrefix}.${idx}`;
      if (seenNames.has(label)) {
        issues.push(issue(field, `成员名称重复: ${label} (同一主管下成员名称与别名须唯一)`, 'subagent_duplicate_name'));
      }
      seenNames.add(label);

      totalCount += 1;
      if (totalCount > DELEGATION_MAX_MEMBERS && !totalReported) {
        totalReported = true;
        issues.push(issue('subagents', `成员总数超过上限 ${DELEGATION_MAX_MEMBERS}（当前 ${totalCount}）`, 'subagent_count_exceeded'));
      }

      const nodePath = [...path, label];
      const refId = member.ref_agent_id;
      const ver = member.ref_agent_version;
      const isValidRef = Boolean(refId) && typeof refId === 'string' && isPositiveInt(ver);
      if (isValidRef && refId && stackRefs.includes(refId)) {
        const start = stackRefs.indexOf(refId);
        const cyclePath = [...stackRefs.slice(start), refId];
        issues.push(issue('subagents', `检测到循环引用: ${cyclePath.join(' → ')}`, 'subagent_cycle'));
        return;
      }
      if (depth > DELEGATION_MAX_DEPTH) {
        issues.push(
          issue(field, `委派嵌套深度超过上限 ${DELEGATION_MAX_DEPTH}, 成员路径: ${nodePath.join(' → ')}`, 'subagent_depth_exceeded'),
        );
        return;
      }

      if (!isValidRef || !refId || !isPositiveInt(ver)) return;
      const target = refSpecs[refSpecKey(refId, ver)];
      if (!target) {
        issues.push(issue(`${field}.ref_agent_id`, `引用成员智能体 ${refId} 的版本 v${ver} 不存在或不可用`, 'subagent_ref_missing'));
        return;
      }
      const nested = Array.isArray(target.subagents) ? target.subagents : [];
      if (nested.length > 0) {
        walk({
          members: nested,
          depth: depth + 1,
          stackRefs: [...stackRefs, refId],
          path: nodePath,
          fieldPrefix: `${fieldPrefix}.${idx}.subagents`,
        });
      }
    });
  };

  if (rootMembers.length > 0) {
    walk({ members: rootMembers, depth: 1, stackRefs: [spec.agent_id], path: [spec.agent_id], fieldPrefix: 'subagents' });
  }
  return issues;
}

/** Count expanded member nodes (excluding depth-0 root), guarding active-stack cycles. */
export function countExpandedMembers(spec: AgentSpec, refSpecs: DelegationRefSpecMap): number {
  let total = 0;
  const visit = (members: SubAgentSpec[], stackRefs: Set<string>): void => {
    for (const m of members) {
      total += 1;
      const refId = m.ref_agent_id;
      const ver = m.ref_agent_version;
      if (!refId || !isPositiveInt(ver) || stackRefs.has(refId)) continue;
      const target = refSpecs[refSpecKey(refId, ver)];
      if (target && Array.isArray(target.subagents) && target.subagents.length > 0) {
        const nextStack = new Set(stackRefs);
        nextStack.add(refId);
        visit(target.subagents, nextStack);
      }
    }
  };
  const rootMembers = Array.isArray(spec.subagents) ? spec.subagents : [];
  visit(rootMembers, new Set([spec.agent_id]));
  return total;
}

/** Build star preview nodes in member order for SVG rendering. */
export function buildStarPreviewNodes(spec: AgentSpec, refSpecs: DelegationRefSpecMap = {}): DelegationStarNode[] {
  const members = Array.isArray(spec.subagents) ? spec.subagents : [];
  const supToolCount = (spec.tools ?? []).length;
  return members.map((m, index) => {
    const isRef = Boolean(m.ref_agent_id);
    const refVer = isRef && isPositiveInt(m.ref_agent_version) ? m.ref_agent_version : null;
    const frozen = refVer !== null && m.ref_agent_id ? refSpecs[refSpecKey(m.ref_agent_id, refVer)] : undefined;
    const toolCount = m.tools ? m.tools.length : isRef ? (frozen?.tools ?? []).length : supToolCount;
    return {
      index,
      id: `member-${index}`,
      name: displayMemberName(m),
      kind: isRef ? 'ref' : 'inline',
      versionLabel: refVer !== null ? `v${refVer}` : '内联',
      toolCount,
    };
  });
}
