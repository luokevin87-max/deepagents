import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { DEFAULT_API_BASE } from '../../../api/workflow-api';
import type { IdentitySelection } from '../../../identity';
import { createAgentDraft, getAgent, getAgentDraft, listAgents, saveAgentDraft } from '../../api-agents';
import { PlatformApiError } from '../../api-client';
import { listSkills, type SkillListItem } from '../../tools-skills/api-skills';
import { listTools, type ToolListItem } from '../../tools-skills/api-tools';
import type { AgentSpec, AgentSummary, AgentVersion, SpecIssue, SubAgentSpec } from '../../types';
import { listPublishedVersionsForAgent, loadRefSpecsDetailed } from './delegation-api';
import { DelegationGraphSvg } from './delegation-graph-svg';
import type { DelegationRefSpecMap, DelegationMemberRow, MemberMode } from './delegation-types';
import { buildStarPreviewNodes, displayMemberName, validateDelegationLocally } from './delegation-topology';
import { MemberCard } from './member-card';
import '../../../styles/platform-delegation.css';

export interface DelegationPageProps {
  identity?: IdentitySelection;
  authFetch?: typeof fetch;
  permissions?: string[];
  onNavigate?: (target: string) => void;
  apiBase?: string;
}

let rowSeq = 0;

function nextRowKey(): string {
  rowSeq += 1;
  return `row_${rowSeq}`;
}

function memberIndexFromField(field: string): number | null {
  const match = /^subagents\.(\d+)(?:\.|$)/.exec(field);
  return match ? Number(match[1]) : null;
}

function issuesByMember(issues: SpecIssue[]): Record<number, string[]> {
  const map: Record<number, string[]> = {};
  for (const issue of issues) {
    const idx = memberIndexFromField(issue.field);
    if (idx === null) continue;
    (map[idx] ??= []).push(issue.message_zh);
  }
  return map;
}

function firstIssueMemberIndex(issues: SpecIssue[]): number | null {
  for (const issue of issues) {
    const idx = memberIndexFromField(issue.field);
    if (idx !== null) return idx;
  }
  return null;
}

function rowsFromMembers(members: SubAgentSpec[] | undefined): DelegationMemberRow[] {
  return (Array.isArray(members) ? members : []).map((spec) => ({ _key: nextRowKey(), spec }));
}

function cleanInlineName(rows: DelegationMemberRow[]): string {
  const used = new Set(rows.map((r) => r.spec.name || ''));
  for (let i = 1; i < 500; i += 1) {
    const cand = `member_${i}`;
    if (!used.has(cand)) return cand;
  }
  return `member_${Date.now()}`;
}

function cleanMemberForSave(m: SubAgentSpec): SubAgentSpec {
  if (m.ref_agent_id !== undefined && m.ref_agent_id !== null) {
    const out: SubAgentSpec = { ref_agent_id: m.ref_agent_id, ref_agent_version: m.ref_agent_version ?? null, mode: 'isolated' };
    if (m.alias_name) out.alias_name = m.alias_name;
    return out;
  }
  return {
    name: m.name ?? '',
    description: m.description ?? '',
    system_prompt: m.system_prompt ?? '',
    model: m.model ?? null,
    tools: m.tools ?? null,
    skills: m.skills ?? null,
    interrupt_on: m.interrupt_on ?? null,
    model_call_run_limit: m.model_call_run_limit ?? null,
    tool_call_run_limit: m.tool_call_run_limit ?? null,
    no_progress_threshold: m.no_progress_threshold ?? null,
    mode: 'isolated',
  };
}

export function DelegationPage(props: DelegationPageProps) {
  const apiBase = props.apiBase ?? DEFAULT_API_BASE;
  const authFetch = props.authFetch;
  const canEdit = (props.permissions ?? []).includes('edit');

  const [agents, setAgents] = useState<AgentSummary[]>([]);
  const [supervisorValue, setSupervisorValue] = useState('');
  const [baseSpec, setBaseSpec] = useState<AgentSpec | null>(null);
  const [revision, setRevision] = useState<number | null>(null);
  const [rows, setRows] = useState<DelegationMemberRow[]>([]);
  const [selectedIndex, setSelectedIndex] = useState<number | null>(null);
  const [refSpecs, setRefSpecs] = useState<DelegationRefSpecMap>({});
  const [versionsByAgent, setVersionsByAgent] = useState<Record<string, AgentVersion[]>>({});
  const [toolOptions, setToolOptions] = useState<ToolListItem[]>([]);
  const [skillOptions, setSkillOptions] = useState<SkillListItem[]>([]);
  const [loadingDraft, setLoadingDraft] = useState(false);
  const [saving, setSaving] = useState(false);
  const [serverIssues, setServerIssues] = useState<SpecIssue[]>([]);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saveSuccessRevision, setSaveSuccessRevision] = useState<number | null>(null);
  const [pageError, setPageError] = useState<string | null>(null);
  const [refLoadError, setRefLoadError] = useState<string | null>(null);
  const applySeqRef = useRef<Record<string, number>>({});

  useEffect(() => {
    let cancelled = false;
    listAgents(apiBase, authFetch)
      .then((res) => {
        if (cancelled) return;
        setAgents(res.agents);
        setSupervisorValue((prev) => {
          if (prev) return prev;
          const firstDraft = res.agents.find((a) => a.draft_revision !== undefined && a.draft_revision !== null) ?? res.agents[0];
          return firstDraft ? `draft:${firstDraft.agent_id}` : '';
        });
      })
      .catch((err: unknown) => {
        if (!cancelled) setPageError(err instanceof Error ? err.message : '加载智能体列表失败');
      });
    listTools(undefined, apiBase, authFetch)
      .then((tools) => { if (!cancelled) setToolOptions(tools); })
      .catch(() => { if (!cancelled) setToolOptions([]); });
    listSkills(apiBase, authFetch)
      .then((skills) => { if (!cancelled) setSkillOptions(skills); })
      .catch(() => { if (!cancelled) setSkillOptions([]); });
    return () => { cancelled = true; };
  }, [apiBase, authFetch]);

  const supervisorId = supervisorValue.startsWith('draft:') ? supervisorValue.slice(6) : supervisorValue;

  useEffect(() => {
    if (!supervisorId) return undefined;
    let cancelled = false;
    setLoadingDraft(true);
    setSaveSuccessRevision(null);
    setServerIssues([]);
    setSaveError(null);
    setPageError(null);

    (async () => {
      try {
        const draft = await getAgentDraft(supervisorId, apiBase, authFetch);
        if (cancelled) return;
        setBaseSpec(draft.spec);
        setRevision(draft.revision);
        setRows(rowsFromMembers(draft.spec.subagents));
      } catch {
        try {
          const detail = await getAgent(supervisorId, apiBase, authFetch);
          if (cancelled) return;
          const spec = detail.spec;
          setBaseSpec(spec);
          setRevision(detail.draft ? detail.draft.revision : null);
          setRows(rowsFromMembers(spec.subagents));
        } catch (err: unknown) {
          if (!cancelled) {
            setBaseSpec(null);
            setRows([]);
            setRevision(null);
            setPageError(err instanceof Error ? err.message : '加载主管草稿失败');
          }
        }
      } finally {
        if (!cancelled) {
          setSelectedIndex(null);
          setLoadingDraft(false);
        }
      }
    })();
    return () => { cancelled = true; };
  }, [supervisorId, apiBase, authFetch]);

  const refDepsKey = useMemo(
    () => rows.map((r) => `${r.spec.ref_agent_id || ''}@${r.spec.ref_agent_version ?? ''}`).join('|'),
    [rows],
  );

  useEffect(() => {
    let cancelled = false;
    const subagents = rows.map((r) => r.spec);
    loadRefSpecsDetailed(subagents, apiBase, authFetch)
      .then((result) => {
        if (cancelled) return;
        setRefSpecs(result.refSpecs);
        setRefLoadError(result.transientError);
      })
      .catch(() => {
        if (cancelled) return;
        setRefSpecs({});
        setRefLoadError('引用版本信息加载失败，请稍后重试');
      });

    const refIds = Array.from(new Set(rows.map((r) => r.spec.ref_agent_id).filter((id): id is string => Boolean(id))));
    refIds.forEach((id) => {
      listPublishedVersionsForAgent(id, apiBase, authFetch)
        .then((list) => {
          if (cancelled) return;
          setVersionsByAgent((prev) => ({ ...prev, [id]: list }));
        })
        .catch(() => undefined);
    });
    return () => { cancelled = true; };
    // refDepsKey captures all ref id/version edits so name-only edits do not refetch.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refDepsKey, apiBase, authFetch]);

  const specWithMembers = useMemo<AgentSpec | null>(() => {
    if (!baseSpec) return null;
    return { ...baseSpec, subagents: rows.map((r) => r.spec) };
  }, [baseSpec, rows]);

  const rawLocalIssues = useMemo<SpecIssue[]>(() => {
    if (!specWithMembers) return [];
    return validateDelegationLocally(specWithMembers, refSpecs);
  }, [specWithMembers, refSpecs]);

  const localIssues = useMemo<SpecIssue[]>(
    () => (refLoadError ? rawLocalIssues.filter((item) => item.code !== 'subagent_ref_missing') : rawLocalIssues),
    [rawLocalIssues, refLoadError],
  );

  const memberErrors = useMemo<Record<number, string[]>>(
    () => issuesByMember([...localIssues, ...serverIssues]),
    [localIssues, serverIssues],
  );

  const focusFirstIssueMember = useCallback((issues: SpecIssue[]) => {
    const idx = firstIssueMemberIndex(issues);
    if (idx === null) return;
    setSelectedIndex(idx);
    const el = document.querySelector(`[data-testid="pa.dlg.member.${idx}"]`);
    if (el && typeof (el as HTMLElement).scrollIntoView === 'function') {
      (el as HTMLElement).scrollIntoView({ block: 'nearest' });
    }
  }, []);

  const starNodes = useMemo(() => {
    if (!specWithMembers) return [];
    return buildStarPreviewNodes(specWithMembers, refSpecs);
  }, [specWithMembers, refSpecs]);

  const publishedAgents = useMemo(
    () => agents.filter((a) => (a.latest_version !== undefined && a.latest_version !== null && a.latest_version > 0)
      || a.status === 'staging' || a.status === 'production'),
    [agents],
  );

  const handleAddInline = () => {
    const spec: SubAgentSpec = {
      name: cleanInlineName(rows),
      description: '成员职责描述',
      system_prompt: '你是团队成员, 请根据职责完成子任务。',
      tools: null,
      skills: null,
      mode: 'isolated',
    };
    setRows((prev) => [...prev, { _key: nextRowKey(), spec }]);
    setSelectedIndex(rows.length);
    setSaveSuccessRevision(null);
  };

  const applyRefAgentToRow = useCallback(
    async (rowKey: string, agentId: string, keepAlias?: string | null) => {
      const seq = (applySeqRef.current[rowKey] ?? 0) + 1;
      applySeqRef.current[rowKey] = seq;
      let list: AgentVersion[] = [];
      try {
        list = agentId ? await listPublishedVersionsForAgent(agentId, apiBase, authFetch) : [];
      } catch {
        list = [];
      }
      if (applySeqRef.current[rowKey] !== seq) return;
      if (agentId) {
        setVersionsByAgent((prev) => ({ ...prev, [agentId]: list }));
      }
      setRows((prev) =>
        prev.map((r) => {
          if (r._key !== rowKey) return r;
          const nextSpec: SubAgentSpec = {
            ref_agent_id: agentId,
            ref_agent_version: list.length > 0 ? list[0].version : null,
            mode: 'isolated',
          };
          const alias = keepAlias === undefined ? r.spec.alias_name : r.spec.alias_name || keepAlias;
          if (alias) nextSpec.alias_name = alias;
          return { ...r, spec: nextSpec };
        }),
      );
    },
    [apiBase, authFetch],
  );

  const handleAddRef = () => {
    const candidate = publishedAgents.find((a) => a.agent_id !== supervisorId) ?? publishedAgents[0];
    const targetId = candidate?.agent_id ?? '';
    const key = nextRowKey();
    const spec: SubAgentSpec = {
      ref_agent_id: targetId,
      ref_agent_version: candidate?.latest_version ?? null,
      mode: 'isolated',
    };
    setRows((prev) => [...prev, { _key: key, spec }]);
    setSelectedIndex(rows.length);
    setSaveSuccessRevision(null);
    if (targetId) void applyRefAgentToRow(key, targetId);
  };

  const handleSwitchMode = (index: number, mode: MemberMode) => {
    if (mode === 'inline') {
      const spec: SubAgentSpec = {
        name: cleanInlineName(rows.filter((_r, i) => i !== index)),
        description: '成员职责描述',
        system_prompt: '你是团队成员, 请根据职责完成子任务。',
        mode: 'isolated',
      };
      setRows((prev) => prev.map((r, idx) => (idx === index ? { ...r, spec } : r)));
      return;
    }
    const candidate = publishedAgents.find((a) => a.agent_id !== supervisorId) ?? publishedAgents[0];
    const targetId = candidate?.agent_id ?? '';
    const immediate: SubAgentSpec = {
      ref_agent_id: targetId,
      ref_agent_version: candidate?.latest_version ?? null,
      mode: 'isolated',
    };
    const key = rows[index]?._key;
    setRows((prev) => prev.map((r, idx) => (idx === index ? { ...r, spec: immediate } : r)));
    if (key && targetId) void applyRefAgentToRow(key, targetId);
  };

  const handleRemove = (index: number) => {
    setRows((prev) => prev.filter((_r, idx) => idx !== index));
    setSelectedIndex((prev) => (prev === index ? null : prev !== null && prev > index ? prev - 1 : prev));
    setSaveSuccessRevision(null);
  };

  const handleSave = async () => {
    if (!canEdit || saving || !specWithMembers) return;
    setSaveSuccessRevision(null);
    setSaveError(null);
    if (localIssues.length > 0) {
      // Local topology issues block network save; reasons are listed in pa.dlg.local-issues and marked on member cards.
      focusFirstIssueMember(localIssues);
      setServerIssues([]);
      return;
    }
    setSaving(true);
    const cleanSpec: AgentSpec = { ...specWithMembers, subagents: rows.map((r) => cleanMemberForSave(r.spec)) };
    try {
      const saved = revision === null || revision === undefined
        ? await createAgentDraft(cleanSpec, apiBase, authFetch)
        : await saveAgentDraft(supervisorId, cleanSpec, revision, apiBase, authFetch);
      setRevision(saved.revision);
      setSaveSuccessRevision(saved.revision);
      setServerIssues([]);
    } catch (err: unknown) {
      if (err instanceof PlatformApiError) {
        const nextIssues = err.issues ?? [];
        setServerIssues(nextIssues);
        setSaveError(err.messageZh);
        focusFirstIssueMember(nextIssues);
      } else {
        setSaveError(err instanceof Error ? err.message : '保存草稿失败');
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="pa-dlg-page" data-testid="pa.delegation.page">
      <div className="pa-dlg-toolbar">
        <label className="pa-dlg-supervisor-label">
          选择主管智能体（当前草稿）
          <select
            className="pa-dlg-select"
            data-testid="pa.dlg.supervisor-select"
            value={supervisorValue}
            onChange={(e) => setSupervisorValue(e.target.value)}
          >
            {!supervisorValue ? <option value="">暂无智能体</option> : null}
            {agents.map((a) => (
              <option key={a.agent_id} value={`draft:${a.agent_id}`}>{`${a.title || a.agent_id} (${a.agent_id})`}</option>
            ))}
          </select>
        </label>
        <button type="button" className="wf-btn" data-testid="pa.dlg.add-inline" disabled={!canEdit || !baseSpec} onClick={handleAddInline}>
          添加内联成员
        </button>
        <button type="button" className="wf-btn" data-testid="pa.dlg.add-ref" disabled={!canEdit || !baseSpec} onClick={handleAddRef}>
          添加引用成员
        </button>
        <button
          type="button"
          className="wf-btn wf-btn-primary"
          data-testid="pa.dlg.save"
          disabled={!canEdit || saving || loadingDraft || !baseSpec}
          onClick={() => void handleSave()}
        >
          {saving ? '保存中…' : '保存草稿'}
        </button>
        {revision !== null ? <span className="pa-dlg-hint">当前草稿 revision: {revision}</span> : <span className="pa-dlg-hint">尚无草稿, 保存时新建</span>}
      </div>

      <p className="pa-dlg-rule-note">
        版本锁定与拓扑口径说明: 根主管为第 0 层，成员最大嵌套深度 2 层，展开成员总数上限 16；引用成员按固定版本 pin 编译，成员后续发新版不影响主管已发布版本。
        引用成员在模型委派时使用别名/智能体 ID 作为成员名；内联成员 tools 留空(未设置)继承主管白名单子集，显式空列表表示不使用业务工具。
      </p>

      {pageError ? <div className="pa-dlg-issues-server" role="alert">{pageError}</div> : null}
      {refLoadError ? (
        <div className="pa-dlg-issues-server" data-testid="pa.dlg.ref-load-warning" role="status">
          {refLoadError}
        </div>
      ) : null}
      {loadingDraft ? <div className="pa-dlg-hint">正在加载主管草稿…</div> : null}

      <div className="pa-dlg-layout">
        <div className="pa-dlg-members-col">
          {localIssues.length > 0 ? (
            <div className="pa-dlg-issues-local" data-testid="pa.dlg.local-issues" role="status">
              <div>本地拓扑校验未通过（保存前请修正，当前已拦截提交）:</div>
              <ul>
                {localIssues.map((iss, idx) => <li key={`${iss.field}-${idx}`}>{iss.message_zh}</li>)}
              </ul>
            </div>
          ) : null}

          {rows.map((row, index) => (
            <MemberCard
              key={row._key}
              index={index}
              member={row.spec}
              selected={selectedIndex === index}
              readonly={!canEdit}
              hasError={Boolean(memberErrors[index]?.length)}
              errors={memberErrors[index] ?? []}
              publishedAgents={publishedAgents}
              versions={row.spec.ref_agent_id ? versionsByAgent[row.spec.ref_agent_id] ?? [] : []}
              frozenSpec={row.spec.ref_agent_id && row.spec.ref_agent_version
                ? refSpecs[`${row.spec.ref_agent_id}@${row.spec.ref_agent_version}`]
                : undefined}
              toolOptions={toolOptions}
              skillOptions={skillOptions}
              onChange={(idx, next) => {
                setRows((prev) => prev.map((r, i) => (i === idx ? { ...r, spec: next } : r)));
                setSelectedIndex(idx);
                setSaveSuccessRevision(null);
              }}
              onSelect={(idx) => setSelectedIndex(idx)}
              onRemove={handleRemove}
              onSwitchMode={handleSwitchMode}
              onRefAgentChange={(idx, agentId) => {
                const key = rows[idx]?._key;
                if (key) void applyRefAgentToRow(key, agentId, rows[idx]?.spec.alias_name);
              }}
            />
          ))}

          {saveError ? <div className="pa-dlg-issues-server">{saveError}</div> : null}
          {serverIssues.length > 0 ? (
            <div className="pa-dlg-issues-server" data-testid="pa.dlg.save-issues" role="alert">
              <div>服务端校验返回以下问题:</div>
              <ul>
                {serverIssues.map((iss, idx) => <li key={`${iss.field}-${idx}`}>{iss.message_zh}</li>)}
              </ul>
            </div>
          ) : null}
          {saveSuccessRevision !== null ? (
            <div className="pa-dlg-save-success" data-testid="pa.dlg.save-success">
              草稿保存成功，当前 revision 为 {saveSuccessRevision}
            </div>
          ) : null}
          {specWithMembers && starNodes.length > 0 ? (
            <div className="pa-dlg-hint">当前成员数: {starNodes.length}，选中成员: {selectedIndex !== null ? displayMemberName(rows[selectedIndex]?.spec ?? {}) : '未选中'}</div>
          ) : null}
        </div>

        <aside className="pa-dlg-preview-col">
          <h3 className="pa-dlg-preview-title">主管 → 成员 实时星型预览</h3>
          <DelegationGraphSvg
            supervisorLabel={specWithMembers ? specWithMembers.title || specWithMembers.agent_id : '主管'}
            nodes={starNodes}
            selectedIndex={selectedIndex}
            onSelectMember={(idx) => setSelectedIndex(idx)}
          />
        </aside>
      </div>
    </div>
  );
}
