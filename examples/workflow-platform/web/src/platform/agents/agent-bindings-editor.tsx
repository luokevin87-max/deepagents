import { useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { createAgentDraft, getAgentDraft, saveAgentDraft } from '../api-agents';
import { PlatformApiError } from '../api-client';
import type { SkillBinding, ToolBinding } from '../types';
import { listSkills, type SkillListItem } from '../tools-skills/api-skills';
import { extractApiErrorInfo, listTools, type ToolListItem } from '../tools-skills/api-tools';
import type { AgentSpec } from '../types';

export interface AgentBindingsEditorProps {
  tools: ToolBinding[];
  skills: SkillBinding[];
  onChange: (tools: ToolBinding[], skills: SkillBinding[]) => void;
  readonly?: boolean;
  authFetch?: typeof fetch;
  apiBase?: string;
}

interface RowModel {
  id: string;
  label: string;
  versions: number[];
  latest: number;
  origin: string;
}

function uniqueDesc(values: number[]): number[] {
  return Array.from(new Set(values)).sort((a, b) => b - a);
}

export function AgentBindingsEditor({ tools, skills, onChange, readonly = false, authFetch, apiBase = DEFAULT_API_BASE }: AgentBindingsEditorProps) {
  const [availTools, setAvailTools] = useState<ToolListItem[]>([]);
  const [availSkills, setAvailSkills] = useState<SkillListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const [pickedVersions, setPickedVersions] = useState<Record<string, number>>({});

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setLoadError(null);
    Promise.all([listTools(undefined, apiBase, authFetch), listSkills(apiBase, authFetch)])
      .then(([toolList, skillList]) => {
        if (cancelled) return;
        setAvailTools(toolList.filter((t) => !t.tool_id.toLowerCase().includes('invoice')));
        setAvailSkills(skillList);
      })
      .catch((err: unknown) => {
        if (!cancelled) setLoadError(err instanceof PlatformApiError ? err.messageZh : '加载可绑定工具或技能列表失败');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, authFetch, reloadTick]);

  const toolRows: RowModel[] = [];
  const seenToolIds = new Set<string>();
  for (const item of availTools) {
    seenToolIds.add(item.tool_id);
    toolRows.push({
      id: item.tool_id,
      label: item.name || item.tool_id,
      versions: uniqueDesc(item.available_versions && item.available_versions.length ? item.available_versions : [item.version]),
      latest: item.available_versions?.[0] ?? item.version,
      origin: item.origin === 'builtin' ? '内置' : 'HTTP',
    });
  }
  for (const pin of tools) {
    if (seenToolIds.has(pin.tool_id)) continue;
    seenToolIds.add(pin.tool_id);
    toolRows.push({ id: pin.tool_id, label: pin.tool_id, versions: [pin.tool_version], latest: pin.tool_version, origin: '已绑定' });
  }

  const skillRows: RowModel[] = [];
  const seenSkillIds = new Set<string>();
  for (const item of availSkills) {
    seenSkillIds.add(item.skill_id);
    skillRows.push({
      id: item.skill_id,
      label: item.name || item.skill_id,
      versions: uniqueDesc(item.available_versions && item.available_versions.length ? item.available_versions : [item.version]),
      latest: item.available_versions?.[0] ?? item.version,
      origin: '技能包',
    });
  }
  for (const pin of skills) {
    if (seenSkillIds.has(pin.skill_id)) continue;
    seenSkillIds.add(pin.skill_id);
    skillRows.push({ id: pin.skill_id, label: pin.skill_id, versions: [pin.skill_version], latest: pin.skill_version, origin: '已绑定' });
  }

  const toolVersionOf = (row: RowModel): number => {
    const pin = tools.find((t) => t.tool_id === row.id);
    return pin?.tool_version ?? pickedVersions[`t:${row.id}`] ?? row.latest;
  };

  const skillVersionOf = (row: RowModel): number => {
    const pin = skills.find((s) => s.skill_id === row.id);
    return pin?.skill_version ?? pickedVersions[`s:${row.id}`] ?? row.latest;
  };

  return (
    <div className="pa-bindings-editor" data-testid="pa.bindings.editor">
      {loading ? <div className="pa-field-hint">正在加载可绑定的工具与技能…</div> : null}
      {loadError ? (
        <div className="pa-error-banner" role="alert" data-testid="pa.bindings.error">
          <div>{loadError}</div>
          <button type="button" className="wf-btn" data-testid="pa.bindings.retry" onClick={() => setReloadTick((n) => n + 1)}>重试</button>
        </div>
      ) : null}

      <div className="pa-binding-group">
        <h4 className="pa-binding-group-title">工具版本绑定</h4>
        {toolRows.length === 0 && !loading ? <div className="pa-field-hint">暂无可绑定的工具</div> : null}
        {toolRows.map((row) => {
          const checked = tools.some((t) => t.tool_id === row.id);
          const version = toolVersionOf(row);
          const options = Array.from(new Set([version, ...row.versions])).sort((a, b) => b - a);
          return (
            <div className="pa-binding-row" key={row.id}>
              <label className="pa-checkbox-inline">
                <input
                  type="checkbox"
                  data-testid={`pa.bindings.tool.${row.id}`}
                  checked={checked}
                  disabled={readonly}
                  onChange={(e) => {
                    if (e.target.checked) {
                      onChange([...tools.filter((t) => t.tool_id !== row.id), { tool_id: row.id, tool_version: version }], skills);
                    } else {
                      onChange(tools.filter((t) => t.tool_id !== row.id), skills);
                    }
                  }}
                />
                <span>{row.label}</span>
                <span className="pa-mono">({row.id})</span>
              </label>
              <span className="pa-domain-tag">{row.origin}</span>
              <select
                className="pa-input pa-binding-version-select"
                aria-label={`工具 ${row.id} 版本`}
                data-testid={`pa.bindings.tool-version.${row.id}`}
                value={version}
                disabled={readonly}
                onChange={(e) => {
                  const nextVersion = Number(e.target.value);
                  if (!Number.isInteger(nextVersion) || nextVersion < 1) return;
                  setPickedVersions((prev) => ({ ...prev, [`t:${row.id}`]: nextVersion }));
                  if (checked) {
                    onChange(tools.map((t) => (t.tool_id === row.id ? { ...t, tool_version: nextVersion } : t)), skills);
                  }
                }}
              >
                {options.map((v) => (
                  <option key={v} value={v}>v{v}</option>
                ))}
              </select>
            </div>
          );
        })}
      </div>

      <div className="pa-binding-group">
        <h4 className="pa-binding-group-title">技能包版本绑定</h4>
        {skillRows.length === 0 && !loading ? <div className="pa-field-hint">暂无可绑定的技能包</div> : null}
        {skillRows.map((row) => {
          const checked = skills.some((s) => s.skill_id === row.id);
          const version = skillVersionOf(row);
          const options = Array.from(new Set([version, ...row.versions])).sort((a, b) => b - a);
          return (
            <div className="pa-binding-row" key={row.id}>
              <label className="pa-checkbox-inline">
                <input
                  type="checkbox"
                  data-testid={`pa.bindings.skill.${row.id}`}
                  checked={checked}
                  disabled={readonly}
                  onChange={(e) => {
                    if (e.target.checked) {
                      onChange(tools, [...skills.filter((s) => s.skill_id !== row.id), { skill_id: row.id, skill_version: version }]);
                    } else {
                      onChange(tools, skills.filter((s) => s.skill_id !== row.id));
                    }
                  }}
                />
                <span>{row.label}</span>
                <span className="pa-mono">({row.id})</span>
              </label>
              <span className="pa-domain-tag">{row.origin}</span>
              <select
                className="pa-input pa-binding-version-select"
                aria-label={`技能 ${row.id} 版本`}
                data-testid={`pa.bindings.skill-version.${row.id}`}
                value={version}
                disabled={readonly}
                onChange={(e) => {
                  const nextVersion = Number(e.target.value);
                  if (!Number.isInteger(nextVersion) || nextVersion < 1) return;
                  setPickedVersions((prev) => ({ ...prev, [`s:${row.id}`]: nextVersion }));
                  if (checked) {
                    onChange(tools, skills.map((s) => (s.skill_id === row.id ? { ...s, skill_version: nextVersion } : s)));
                  }
                }}
              >
                {options.map((v) => (
                  <option key={v} value={v}>v{v}</option>
                ))}
              </select>
            </div>
          );
        })}
      </div>
    </div>
  );
}

export interface AgentDraftBindingsPanelProps {
  agentId: string;
  initialSpec: AgentSpec;
  revision: number | null;
  hasDraft: boolean;
  readonly: boolean;
  authFetch?: typeof fetch;
  onSaved?: (spec: AgentSpec, revision: number) => void;
}

export function AgentDraftBindingsPanel({
  agentId,
  initialSpec,
  revision,
  hasDraft,
  readonly,
  authFetch,
  onSaved,
}: AgentDraftBindingsPanelProps) {
  const [tools, setTools] = useState<ToolBinding[]>(initialSpec.tools ?? []);
  const [skills, setSkills] = useState<SkillBinding[]>(initialSpec.skills ?? []);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [conflicted, setConflicted] = useState(false);

  useEffect(() => {
    setTools(initialSpec.tools ?? []);
    setSkills(initialSpec.skills ?? []);
    setConflicted(false);
  }, [agentId, initialSpec, revision]);

  const handleReload = async () => {
    setBusy(true);
    try {
      const fresh = await getAgentDraft(agentId, DEFAULT_API_BASE, authFetch);
      setTools(fresh.spec.tools ?? []);
      setSkills(fresh.spec.skills ?? []);
      setConflicted(false);
      setError(null);
      setNotice(`已加载服务端最新草稿（revision ${fresh.revision}）`);
      onSaved?.(fresh.spec, fresh.revision);
    } catch (err) {
      setError(err instanceof Error ? err.message : '重新加载草稿失败');
    } finally {
      setBusy(false);
    }
  };

  const handleSave = async () => {
    setBusy(true);
    setNotice(null);
    setError(null);
    setConflicted(false);
    try {
      const saved = hasDraft
        ? await (async () => {
            const fresh = await getAgentDraft(agentId, DEFAULT_API_BASE, authFetch);
            const spec: AgentSpec = { ...fresh.spec, agent_id: agentId, tools, skills };
            return saveAgentDraft(agentId, spec, fresh.revision, DEFAULT_API_BASE, authFetch);
          })()
        : await createAgentDraft({ ...initialSpec, agent_id: agentId, tools, skills }, DEFAULT_API_BASE, authFetch);
      setNotice(`绑定已保存（revision ${saved.revision}）`);
      onSaved?.(saved.spec, saved.revision);
    } catch (err) {
      if (err instanceof PlatformApiError) {
        if (err.status === 409) {
          setConflicted(true);
          setError(`草稿已被他人修改，请重新加载最新草稿：${err.messageZh}`);
        } else if (extractApiErrorInfo(err).issues.length > 0) {
          const found = extractApiErrorInfo(err);
          setError(`${found.messageZh}：${found.issues.map((i) => i.message_zh).join('；')}`);
        } else {
          setError(err.messageZh);
        }
      } else {
        setError(err instanceof Error ? err.message : '保存绑定失败');
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="pa-info-card" data-testid="pa.agent.bindings-panel">
      <h3>工具与技能绑定</h3>
      <p className="pa-page-subtitle">勾选工具与技能包并固定版本（pin），保存后写入当前草稿 spec。</p>
      {notice ? <div className="pa-notice-banner" data-testid="pa.agent.bindings.notice">{notice}</div> : null}
      {error ? (
        <div className="pa-error-banner" role="alert" data-testid="pa.agent.bindings.error">
          <span>{error}</span>
          {conflicted ? (
            <button type="button" className="wf-btn" data-testid="pa.agent.bindings.reload" disabled={busy} onClick={() => void handleReload()}>
              重新加载最新草稿
            </button>
          ) : null}
        </div>
      ) : null}
      <AgentBindingsEditor tools={tools} skills={skills} onChange={(t, s) => { setTools(t); setSkills(s); }} readonly={readonly} authFetch={authFetch} />
      <div className="pa-form-actions">
        <button type="button" className="wf-btn wf-btn-primary" data-testid="pa.agent.bindings.save" disabled={readonly || busy} onClick={() => void handleSave()}>
          {busy ? '保存中…' : '保存绑定到草稿'}
        </button>
      </div>
    </div>
  );
}
