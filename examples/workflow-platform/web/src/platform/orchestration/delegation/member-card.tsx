import { useState } from 'react';
import type { AgentSpec, AgentSummary, AgentVersion, SkillBinding, SubAgentSpec, ToolBinding } from '../../types';
import type { ToolListItem } from '../../tools-skills/api-tools';
import type { SkillListItem } from '../../tools-skills/api-skills';
import { displayMemberName } from './delegation-topology';
import type { MemberMode } from './delegation-types';

export interface MemberCardProps {
  index: number;
  member: SubAgentSpec;
  selected: boolean;
  readonly: boolean;
  hasError?: boolean;
  errors?: string[];
  publishedAgents: AgentSummary[];
  versions: AgentVersion[];
  frozenSpec?: AgentSpec;
  toolOptions: ToolListItem[];
  skillOptions: SkillListItem[];
  onChange: (index: number, next: SubAgentSpec) => void;
  onSelect: (index: number) => void;
  onRemove: (index: number) => void;
  onSwitchMode: (index: number, mode: MemberMode) => void;
  onRefAgentChange: (index: number, agentId: string) => void;
}

type LimitField = 'model_call_run_limit' | 'tool_call_run_limit' | 'no_progress_threshold';

const LIMIT_ERROR_TEXT: Record<LimitField, string> = {
  model_call_run_limit: '模型调用限额需为大于等于 1 的整数',
  tool_call_run_limit: '工具调用限额需为大于等于 1 的整数',
  no_progress_threshold: '无进展阈值需为大于等于 0 的整数',
};

function pinVersions(options: number[] | undefined, fallback: number): number[] {
  const base = Array.isArray(options) && options.length > 0 ? options : [fallback];
  return Array.from(new Set([fallback, ...base])).sort((a, b) => b - a);
}

export function MemberCard(props: MemberCardProps) {
  const { index, member, selected, readonly } = props;
  const isRef = Boolean(member.ref_agent_id !== undefined && member.ref_agent_id !== null && member.ref_agent_id !== '')
    || (member.ref_agent_id === '' && !member.name);

  const updateInline = (patch: Partial<SubAgentSpec>) => {
    props.onChange(index, { ...member, ...patch });
  };

  const toggleTool = (item: ToolListItem, checked: boolean) => {
    const current = member.tools ?? [];
    const latest = item.available_versions && item.available_versions.length > 0 ? item.available_versions[0] : item.version;
    const next: ToolBinding[] = checked
      ? [...current.filter((t) => t.tool_id !== item.tool_id), { tool_id: item.tool_id, tool_version: latest }]
      : current.filter((t) => t.tool_id !== item.tool_id);
    const approval: Record<string, boolean> = { ...(member.interrupt_on ?? {}) } as Record<string, boolean>;
    if (!checked) {
      delete approval[item.tool_id];
    }
    updateInline({
      tools: next,
      interrupt_on: Object.keys(approval).length > 0 ? approval : null,
    });
  };

  const toggleToolApproval = (toolId: string, checked: boolean) => {
    const approval: Record<string, boolean> = { ...(member.interrupt_on ?? {}) } as Record<string, boolean>;
    if (checked) {
      approval[toolId] = true;
    } else {
      delete approval[toolId];
    }
    updateInline({ interrupt_on: Object.keys(approval).length > 0 ? approval : null });
  };

  const changeToolVersion = (toolId: string, version: number) => {
    const current = member.tools ?? [];
    updateInline({ tools: current.map((t) => (t.tool_id === toolId ? { ...t, tool_version: version } : t)) });
  };

  const toggleSkill = (item: SkillListItem, checked: boolean) => {
    const current = member.skills ?? [];
    const latest = item.available_versions && item.available_versions.length > 0 ? item.available_versions[0] : item.version;
    const next: SkillBinding[] = checked
      ? [...current.filter((s) => s.skill_id !== item.skill_id), { skill_id: item.skill_id, skill_version: latest }]
      : current.filter((s) => s.skill_id !== item.skill_id);
    updateInline({ skills: next });
  };

  const changeSkillVersion = (skillId: string, version: number) => {
    const current = member.skills ?? [];
    updateInline({ skills: current.map((s) => (s.skill_id === skillId ? { ...s, skill_version: version } : s)) });
  };

  const [limitErrors, setLimitErrors] = useState<Partial<Record<LimitField, string>>>({});

  const applyLimit = (field: LimitField, raw: string, min: number) => {
    if (!raw.trim()) {
      setLimitErrors((prev) => {
        const next = { ...prev };
        delete next[field];
        return next;
      });
      updateInline({ [field]: null });
      return;
    }
    const num = Number(raw);
    if (!Number.isInteger(num) || num < min) {
      setLimitErrors((prev) => ({ ...prev, [field]: LIMIT_ERROR_TEXT[field] }));
      return;
    }
    setLimitErrors((prev) => {
      const next = { ...prev };
      delete next[field];
      return next;
    });
    updateInline({ [field]: num });
  };

  const versionRows: AgentVersion[] = props.versions.length > 0
    ? props.versions
    : member.ref_agent_version
      ? [{ agent_id: member.ref_agent_id ?? '', version: member.ref_agent_version, status: 'selected', spec: {} as AgentSpec, spec_sha256: '' }]
      : [];

  const refAgents = props.publishedAgents;
  const refAgentMissingInList = Boolean(member.ref_agent_id) && !refAgents.some((a) => a.agent_id === member.ref_agent_id);
  const routingName = member.alias_name || member.ref_agent_id || '';

  return (
    <div
      className={`pa-dlg-member-card${selected ? ' pa-dlg-member-selected' : ''}${props.hasError ? ' pa-dlg-member-error' : ''}`}
      data-testid={`pa.dlg.member.${index}`}
      data-selected={selected ? 'true' : 'false'}
      data-has-error={props.hasError ? 'true' : 'false'}
      onClick={() => props.onSelect(index)}
    >
      {props.errors && props.errors.length > 0 ? (
        <div className="pa-dlg-member-errors" data-testid={`pa.dlg.member-errors.${index}`} role="alert">
          {props.errors.map((message, idx) => (
            <div key={`${idx}-${message}`}>{message}</div>
          ))}
        </div>
      ) : null}
      <div className="pa-dlg-member-head">
        <div>
          <span className="pa-dlg-member-mode-tag">{isRef ? '引用已发布智能体（版本 pin）' : '内联成员'}</span>
          <span className="pa-dlg-hint"> · 成员 #{index + 1} · 当前标识 {displayMemberName(member)}</span>
        </div>
        <div className="pa-dlg-head-actions">
          <label className="pa-dlg-field-inline">
            模式{' '}
            <select
              className="pa-dlg-select"
              data-testid={`pa.dlg.member-mode.${index}`}
              value={isRef ? 'ref' : 'inline'}
              disabled={readonly}
              onChange={(e) => props.onSwitchMode(index, e.target.value as MemberMode)}
            >
              <option value="inline">内联成员</option>
              <option value="ref">引用已发布智能体</option>
            </select>
          </label>{' '}
          <button type="button" className="wf-btn" data-testid={`pa.dlg.member-select.${index}`} onClick={(e) => { e.stopPropagation(); props.onSelect(index); }}>
            选中
          </button>{' '}
          <button
            type="button"
            className="wf-btn"
            data-testid={`pa.dlg.member-remove.${index}`}
            disabled={readonly}
            onClick={(e) => { e.stopPropagation(); props.onRemove(index); }}
          >
            删除成员
          </button>
        </div>
      </div>

      {isRef ? (
        <div className="pa-dlg-field-grid">
          <label className="pa-dlg-field">
            引用已发布智能体
            <select
              className="pa-dlg-select"
              data-testid={`pa.dlg.member-ref-agent.${index}`}
              value={member.ref_agent_id ?? ''}
              disabled={readonly}
              onChange={(e) => { e.stopPropagation(); props.onRefAgentChange(index, e.target.value); }}
            >
              <option value="">请选择已发布智能体</option>
              {refAgentMissingInList && member.ref_agent_id ? (
                <option value={member.ref_agent_id}>{member.ref_agent_id}</option>
              ) : null}
              {refAgents.map((a) => (
                <option key={a.agent_id} value={a.agent_id}>{`${a.title || a.agent_id} (${a.agent_id})`}</option>
              ))}
            </select>
          </label>
          <label className="pa-dlg-field">
            锁定版本 pin
            <select
              className="pa-dlg-select"
              data-testid={`pa.dlg.member-ref-version.${index}`}
              value={member.ref_agent_version ?? ''}
              disabled={readonly}
              onChange={(e) => { e.stopPropagation(); updateInline({ ref_agent_version: Number(e.target.value) || null }); }}
            >
              {versionRows.length === 0 ? <option value="">加载版本中或暂无可用版本</option> : null}
              {versionRows.map((v) => (
                <option key={v.version} value={v.version}>{`v${v.version} (${v.status})`}</option>
              ))}
            </select>
          </label>
          <label className="pa-dlg-field">
            团队内别名 (alias_name)
            <input
              className="pa-dlg-input"
              type="text"
              data-testid={`pa.dlg.member-alias.${index}`}
              placeholder="可选别名，不填则用智能体 ID"
              value={member.alias_name ?? ''}
              disabled={readonly}
              readOnly={readonly}
              onChange={(e) => updateInline({ alias_name: e.target.value || null })}
            />
          </label>
          <div className="pa-dlg-hint" data-testid={`pa.dlg.member-routing-hint.${index}`}>
            模型委派时使用别名/智能体 ID 作为成员名: {routingName || '未选定'}
            {props.frozenSpec ? ` · 冻结配置内部成员 ${(props.frozenSpec.subagents ?? []).length} 个, 工具 ${(props.frozenSpec.tools ?? []).length} 个` : ''}
          </div>
        </div>
      ) : (
        <div className="pa-dlg-field-grid">
          <label className="pa-dlg-field">
            成员名称 name
            <input
              className="pa-dlg-input"
              type="text"
              data-testid={`pa.dlg.member-name.${index}`}
              value={member.name ?? ''}
              disabled={readonly}
              readOnly={readonly}
              onChange={(e) => updateInline({ name: e.target.value })}
            />
          </label>
          <label className="pa-dlg-field">
            职责描述 description
            <input
              className="pa-dlg-input"
              type="text"
              data-testid={`pa.dlg.member-desc.${index}`}
              value={member.description ?? ''}
              disabled={readonly}
              readOnly={readonly}
              onChange={(e) => updateInline({ description: e.target.value })}
            />
          </label>
          <label className="pa-dlg-field pa-dlg-field-full">
            系统提示词 system_prompt
            <textarea
              className="pa-dlg-textarea"
              rows={2}
              data-testid={`pa.dlg.member-prompt.${index}`}
              value={member.system_prompt ?? ''}
              disabled={readonly}
              readOnly={readonly}
              onChange={(e) => updateInline({ system_prompt: e.target.value })}
            />
          </label>
          <label className="pa-dlg-field">
            模型覆盖 model
            <input
              className="pa-dlg-input"
              type="text"
              data-testid={`pa.dlg.member-model.${index}`}
              placeholder="留空跟随主管模型"
              value={member.model ?? ''}
              disabled={readonly}
              readOnly={readonly}
              onChange={(e) => updateInline({ model: e.target.value || null })}
            />
          </label>
          <div className="pa-dlg-field-grid">
            <label className="pa-dlg-field">
              模型调用限额
              <input
                className="pa-dlg-input"
                type="number"
                min={1}
                data-testid={`pa.dlg.member-model-limit.${index}`}
                value={member.model_call_run_limit ?? ''}
                disabled={readonly}
                readOnly={readonly}
                onChange={(e) => applyLimit('model_call_run_limit', e.target.value, 1)}
              />
              {limitErrors.model_call_run_limit ? (
                <span className="pa-dlg-field-error" data-testid={`pa.dlg.member-model-limit-error.${index}`}>
                  {limitErrors.model_call_run_limit}
                </span>
              ) : null}
            </label>
            <label className="pa-dlg-field">
              工具调用限额
              <input
                className="pa-dlg-input"
                type="number"
                min={1}
                data-testid={`pa.dlg.member-tool-limit.${index}`}
                value={member.tool_call_run_limit ?? ''}
                disabled={readonly}
                readOnly={readonly}
                onChange={(e) => applyLimit('tool_call_run_limit', e.target.value, 1)}
              />
              {limitErrors.tool_call_run_limit ? (
                <span className="pa-dlg-field-error" data-testid={`pa.dlg.member-tool-limit-error.${index}`}>
                  {limitErrors.tool_call_run_limit}
                </span>
              ) : null}
            </label>
            <label className="pa-dlg-field">
              无进展阈值 no_progress_threshold
              <input
                className="pa-dlg-input"
                type="number"
                min={0}
                data-testid={`pa.dlg.member-no-progress.${index}`}
                placeholder="留空使用默认值"
                value={member.no_progress_threshold ?? ''}
                disabled={readonly}
                readOnly={readonly}
                onChange={(e) => applyLimit('no_progress_threshold', e.target.value, 0)}
              />
              {limitErrors.no_progress_threshold ? (
                <span className="pa-dlg-field-error" data-testid={`pa.dlg.member-no-progress-error.${index}`}>
                  {limitErrors.no_progress_threshold}
                </span>
              ) : null}
            </label>
          </div>
          <div className="pa-dlg-field">
            <div className="pa-dlg-hint">
              工具版本 pin（勾选后形成成员专属白名单；全不勾选为显式空列表 {member.tools === null || member.tools === undefined ? '(当前未设置专属列表: 继承主管工具子集)' : ''}）
            </div>
            <div className="pa-dlg-pins">
              {props.toolOptions.length === 0 ? <div className="pa-dlg-hint">暂无可绑定工具</div> : null}
              {props.toolOptions.map((item) => {
                const pin = (member.tools ?? []).find((t) => t.tool_id === item.tool_id);
                return (
                  <div key={item.tool_id} className="pa-dlg-pin-row">
                    <label>
                      <input
                        type="checkbox"
                        data-testid={`pa.dlg.member-tool.${index}.${item.tool_id}`}
                        checked={Boolean(pin)}
                        disabled={readonly}
                        onChange={(e) => toggleTool(item, e.target.checked)}
                      />{' '}
                      {item.name || item.tool_id} ({item.tool_id})
                    </label>
                    {pin ? (
                      <select
                        className="pa-dlg-select"
                        data-testid={`pa.dlg.member-tool-version.${index}.${item.tool_id}`}
                        value={pin.tool_version}
                        disabled={readonly}
                        onChange={(e) => changeToolVersion(item.tool_id, Number(e.target.value))}
                      >
                        {pinVersions(item.available_versions, pin.tool_version).map((v) => (
                          <option key={v} value={v}>v{v}</option>
                        ))}
                      </select>
                    ) : null}
                    {pin ? (
                      <label className="pa-dlg-approval">
                        <input
                          type="checkbox"
                          data-testid={`pa.dlg.member-tool-approval.${index}.${item.tool_id}`}
                          checked={Boolean(member.interrupt_on?.[item.tool_id])}
                          disabled={readonly}
                          onChange={(e) => toggleToolApproval(item.tool_id, e.target.checked)}
                        />{' '}
                        需人工审批
                      </label>
                    ) : null}
                  </div>
                );
              })}
            </div>
          </div>
          <div className="pa-dlg-field">
            <div className="pa-dlg-hint">技能版本 pin（成员专属固定版本技能目录）</div>
            <div className="pa-dlg-pins">
              {props.skillOptions.length === 0 ? <div className="pa-dlg-hint">暂无可绑定技能包</div> : null}
              {props.skillOptions.map((item) => {
                const pin = (member.skills ?? []).find((s) => s.skill_id === item.skill_id);
                return (
                  <div key={item.skill_id} className="pa-dlg-pin-row">
                    <label>
                      <input
                        type="checkbox"
                        data-testid={`pa.dlg.member-skill.${index}.${item.skill_id}`}
                        checked={Boolean(pin)}
                        disabled={readonly}
                        onChange={(e) => toggleSkill(item, e.target.checked)}
                      />{' '}
                      {item.name || item.skill_id} ({item.skill_id})
                    </label>
                    {pin ? (
                      <select
                        className="pa-dlg-select"
                        data-testid={`pa.dlg.member-skill-version.${index}.${item.skill_id}`}
                        value={pin.skill_version}
                        disabled={readonly}
                        onChange={(e) => changeSkillVersion(item.skill_id, Number(e.target.value))}
                      >
                        {pinVersions(item.available_versions, pin.skill_version).map((v) => (
                          <option key={v} value={v}>v{v}</option>
                        ))}
                      </select>
                    ) : null}
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
