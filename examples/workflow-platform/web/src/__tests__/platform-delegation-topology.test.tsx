import { describe, expect, it } from 'vitest';
import { buildStarPreviewNodes, countExpandedMembers, refSpecKey, validateDelegationLocally } from '../platform/orchestration/delegation/delegation-topology';
import type { DelegationRefSpecMap } from '../platform/orchestration/delegation/delegation-types';
import type { AgentSpec, SubAgentSpec } from '../platform/types';

function inline(name: string, extra: Partial<SubAgentSpec> = {}): SubAgentSpec {
  return { name, description: `${name} 职责`, system_prompt: `${name} 提示`, mode: 'isolated', ...extra };
}

function ref(refId: string, version: number, extra: Partial<SubAgentSpec> = {}): SubAgentSpec {
  return { ref_agent_id: refId, ref_agent_version: version, mode: 'isolated', ...extra };
}

function spec(agentId: string, subagents: SubAgentSpec[] = []): AgentSpec {
  return { agent_id: agentId, title: `标题 ${agentId}`, model: 'offline-demo', system_prompt: '主管提示', subagents };
}

function codes(list: Array<{ code: string }>): string[] {
  return list.map((i) => i.code);
}

describe('委派拓扑前端本地纯函数校验', () => {
  it('检测环路径 A → B → A 与自环，且不误判菱形复用', () => {
    const a = spec('a_root', [ref('b_id', 1)]);
    const b = spec('b_id', [ref('a_root', 1)]);
    const refs: DelegationRefSpecMap = { [refSpecKey('b_id', 1)]: b, [refSpecKey('a_root', 1)]: a };
    const issues = validateDelegationLocally(a, refs);
    expect(codes(issues)).toContain('subagent_cycle');
    expect(issues.some((i) => i.message_zh.includes('a_root → b_id → a_root') && i.message_zh.includes('→'))).toBe(true);

    const selfA = spec('self_a', [ref('self_a', 2)]);
    const selfRefs: DelegationRefSpecMap = { [refSpecKey('self_a', 2)]: selfA };
    expect(validateDelegationLocally(selfA, selfRefs).some((i) => i.message_zh.includes('self_a → self_a'))).toBe(true);

    // Legal diamond DAG: A -> B, C and B -> D, C -> D.
    const da = spec('dia_a', [ref('b_d', 1), ref('c_d', 1)]);
    const db = spec('b_d', [ref('d_d', 1, { alias_name: 'd_from_b' })]);
    const dc = spec('c_d', [ref('d_d', 1, { alias_name: 'd_from_c' })]);
    const dd = spec('d_d');
    const diaRefs: DelegationRefSpecMap = {
      [refSpecKey('b_d', 1)]: db,
      [refSpecKey('c_d', 1)]: dc,
      [refSpecKey('d_d', 1)]: dd,
    };
    expect(validateDelegationLocally(da, diaRefs)).toEqual([]);
  });

  it('深度口径: 深度 1 与 2 通过，深度 3 拒绝并给出路径', () => {
    const root = spec('a_root', [ref('b_id', 1)]);
    expect(validateDelegationLocally(root, { [refSpecKey('b_id', 1)]: spec('b_id') })).toEqual([]);
    const bWithChild = spec('b_id', [inline('b_child')]);
    expect(validateDelegationLocally(root, { [refSpecKey('b_id', 1)]: bWithChild })).toEqual([]);

    const bRefC = spec('b_id', [ref('c_id', 1)]);
    const cRefD = spec('c_id', [ref('d_id', 1)]);
    const deepRefs: DelegationRefSpecMap = { [refSpecKey('b_id', 1)]: bRefC, [refSpecKey('c_id', 1)]: cRefD };
    const deepIssues = validateDelegationLocally(root, deepRefs);
    expect(deepIssues).toHaveLength(1);
    expect(deepIssues[0].message_zh).toContain('委派嵌套深度超过上限 2, 成员路径: ');
    expect(deepIssues[0].message_zh).toContain('→');
    expect(deepIssues[0].field).toBe('subagents.0.subagents.0.subagents.0');
  });

  it('人数口径: 恰好 16 通过，17 拒绝，展开引用成员内部子成员合并计数', () => {
    const s16 = spec('a_root', Array.from({ length: 16 }, (_, i) => inline(`m${i}`)));
    expect(validateDelegationLocally(s16, {})).toEqual([]);
    const s17 = spec('a_root', Array.from({ length: 17 }, (_, i) => inline(`m${i}`)));
    const issues17 = validateDelegationLocally(s17, {});
    expect(issues17.some((i) => i.code === 'subagent_count_exceeded' && i.message_zh.includes('成员总数超过上限 16'))).toBe(true);

    const b15 = spec('b_id', Array.from({ length: 15 }, (_, i) => inline(`c${i}`)));
    const oneRef = spec('a_root', [ref('b_id', 1)]);
    expect(countExpandedMembers(oneRef, { [refSpecKey('b_id', 1)]: b15 })).toBe(16);
    expect(validateDelegationLocally(oneRef, { [refSpecKey('b_id', 1)]: b15 })).toEqual([]);

    const b16 = spec('b_id', Array.from({ length: 16 }, (_, i) => inline(`c${i}`)));
    expect(validateDelegationLocally(oneRef, { [refSpecKey('b_id', 1)]: b16 }).some((i) => i.code === 'subagent_count_exceeded')).toBe(true);
  });

  it('重名、保留名、引用不存在与互斥形态中文提示', () => {
    const dup = spec('a_root', [inline('same_name'), inline('other', { alias_name: 'same_name' })]);
    const dupIssues = validateDelegationLocally(dup, {});
    expect(dupIssues.some((i) => i.message_zh.includes('成员名称重复') && i.message_zh.includes('same_name'))).toBe(true);

    const reserved = spec('a_root', [ref('b_id', 1, { alias_name: 'general-purpose' })]);
    expect(validateDelegationLocally(reserved, { [refSpecKey('b_id', 1)]: spec('b_id') }).some((i) => i.message_zh.includes('general-purpose') && i.message_zh.includes('保留'))).toBe(true);

    const missing = spec('a_root', [ref('no_such_agent', 7)]);
    const missIssues = validateDelegationLocally(missing, {});
    expect(missIssues.some((i) => i.message_zh.includes('no_such_agent') && i.message_zh.includes('7') && i.message_zh.includes('不存在或不可用'))).toBe(true);

    const mixed = spec('a_root', [{ ref_agent_id: 'b_id', ref_agent_version: 1, name: 'leftover', mode: 'isolated' }]);
    expect(codes(validateDelegationLocally(mixed, {}))).toContain('subagent_shape_conflict');
  });

  it('星型预览节点数据随成员变化更新名称/版本/工具数', () => {
    const bV1 = spec('pub_b', [inline('inner_one')]);
    const s = spec('a_root', [inline('worker_one', { tools: [{ tool_id: 't1', tool_version: 1 }] }), ref('pub_b', 1, { alias_name: 'researcher' })]);
    const nodes = buildStarPreviewNodes(s, { [refSpecKey('pub_b', 1)]: { ...bV1, tools: [{ tool_id: 't9', tool_version: 1 }] } });
    expect(nodes).toHaveLength(2);
    expect(nodes[0]).toMatchObject({ name: 'worker_one', kind: 'inline', versionLabel: '内联', toolCount: 1 });
    expect(nodes[1]).toMatchObject({ name: 'researcher', kind: 'ref', versionLabel: 'v1', toolCount: 1 });
  });
});
