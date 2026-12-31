import { useEffect, useState } from 'react';
import { fetchRuntimeModels } from '../api-runtime';
import type { RuntimeModelOption } from '../api-runtime';
import type { AgentDraft, AgentSpec, SkillBinding, SpecIssue, ToolBinding } from '../types';
import { AgentBindingsEditor } from './agent-bindings-editor';

const AGENT_ID_RE = /^[a-z][a-z0-9_-]{1,63}$/;

export interface AgentFormProps {
  mode: 'create' | 'edit';
  initialSpec: AgentSpec;
  expectedRevision?: number | null;
  readonly?: boolean;
  busy?: boolean;
  onSave: (spec: AgentSpec, expectedRevision?: number) => Promise<AgentDraft | null>;
  onSaveAndChat?: (spec: AgentSpec, expectedRevision?: number) => Promise<void> | void;
  onCancel?: () => void;
  externalIssues?: SpecIssue[];
  externalError?: string | null;
  authFetch?: typeof fetch;
  bindingsVisible?: boolean;
}

interface FormFields {
  agent_id: string;
  title: string;
  domain: string;
  business_owner: string;
  tech_owner: string;
  risk_level: 'low' | 'medium' | 'high';
  description: string;
  model: string;
  system_prompt: string;
  model_call_run_limit: string;
  tool_call_run_limit: string;
  no_progress_threshold: string;
}

type FieldKey = keyof FormFields;

function fieldsFromSpec(spec: AgentSpec): FormFields {
  return {
    agent_id: spec.agent_id ?? '',
    title: spec.title ?? '',
    domain: spec.domain ?? '',
    business_owner: spec.business_owner ?? '',
    tech_owner: spec.tech_owner ?? '',
    risk_level: spec.risk_level ?? 'low',
    description: spec.description ?? '',
    model: spec.model ?? 'offline-demo',
    system_prompt: spec.system_prompt ?? '',
    model_call_run_limit: String(spec.model_call_run_limit ?? 10),
    tool_call_run_limit: String(spec.tool_call_run_limit ?? 20),
    no_progress_threshold: String(spec.no_progress_threshold ?? 3),
  };
}

function validateFields(fields: FormFields, mode: 'create' | 'edit'): Record<string, string> {
  const errors: Record<string, string> = {};
  if (mode === 'create' && !AGENT_ID_RE.test(fields.agent_id.trim())) {
    errors.agent_id = 'ID 格式不合法：小写字母开头，可含小写字母/数字/下划线/连字符，2–64 位';
  }
  if (!fields.title.trim()) errors.title = '名称不能为空';
  if (!fields.model.trim()) errors.model = '模型名称不能为空';
  if (!fields.system_prompt.trim()) errors.system_prompt = '系统提示词不能为空';
  return errors;
}

function fieldTestSuffix(field: string): string {
  return field.replace(/_/g, '-');
}

function issuesToErrors(issues?: SpecIssue[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const issue of issues ?? []) {
    if (!out[issue.field]) out[issue.field] = issue.message_zh;
  }
  return out;
}

interface TextInputSpec {
  key: FieldKey;
  label: string;
  testId: string;
  placeholder?: string;
  hint?: string;
  type?: 'text' | 'number';
  min?: number;
}

const BASE_INPUTS: TextInputSpec[] = [
  { key: 'domain', label: '业务域', testId: 'pa.agent.field.domain', placeholder: '例如：法务 / 财务 / 供应链' },
  { key: 'business_owner', label: '业务负责人', testId: 'pa.agent.field.business-owner', placeholder: '业务负责人姓名或账号' },
  { key: 'tech_owner', label: '技术负责人', testId: 'pa.agent.field.tech-owner', placeholder: '技术负责人姓名或账号' },
];

const LIMIT_INPUTS: TextInputSpec[] = [
  { key: 'model_call_run_limit', label: '单次运行模型调用上限', testId: 'pa.agent.field.model-limit', type: 'number', min: 1, hint: '限制单轮任务最大模型调用次数，默认 10' },
  { key: 'tool_call_run_limit', label: '单次运行工具调用上限', testId: 'pa.agent.field.tool-limit', type: 'number', min: 1, hint: '限制单轮任务最大工具调用次数，默认 20' },
  { key: 'no_progress_threshold', label: '无进展阈值', testId: 'pa.agent.field.no-progress', type: 'number', min: 0, hint: '连续无进展达到该次数后终止循环，默认 3' },
];

export function AgentForm(props: AgentFormProps) {
  const { mode, initialSpec, expectedRevision, readonly = false, busy = false } = props;
  const [fields, setFields] = useState<FormFields>(() => fieldsFromSpec(initialSpec));
  const [localErrors, setLocalErrors] = useState<Record<string, string>>({});
  const [tools, setTools] = useState<ToolBinding[]>(() => initialSpec.tools ?? []);
  const [skills, setSkills] = useState<SkillBinding[]>(() => initialSpec.skills ?? []);
  const [modelOptions, setModelOptions] = useState<RuntimeModelOption[]>([]);

  useEffect(() => {
    let cancelled = false;
    fetchRuntimeModels(undefined, props.authFetch)
      .then((res) => {
        if (!cancelled && Array.isArray(res.models)) setModelOptions(res.models);
      })
      .catch(() => {
        if (!cancelled) setModelOptions([{ id: 'offline-demo', label: '内置离线演示模型 (offline-demo)' }]);
      });
    return () => {
      cancelled = true;
    };
  }, [props.authFetch]);

  const baseFingerprint = JSON.stringify(fieldsFromSpec(initialSpec));
  useEffect(() => {
    setFields(JSON.parse(baseFingerprint) as FormFields);
    setLocalErrors({});
  }, [baseFingerprint, mode]);

  useEffect(() => {
    setTools(initialSpec.tools ?? []);
    setSkills(initialSpec.skills ?? []);
  }, [initialSpec.tools, initialSpec.skills]);

  const externalErrors = issuesToErrors(props.externalIssues);
  const errors: Record<string, string> = { ...externalErrors, ...localErrors };
  const update = (key: FieldKey, value: string) => {
    setFields((prev) => ({ ...prev, [key]: value }));
    setLocalErrors((prev) => {
      if (!prev[key]) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
  };

  const buildSpec = (): AgentSpec => {
    const next: AgentSpec = {
      ...initialSpec,
      agent_id: mode === 'edit' ? initialSpec.agent_id : fields.agent_id.trim(),
      title: fields.title.trim(),
      domain: fields.domain.trim(),
      business_owner: fields.business_owner.trim(),
      tech_owner: fields.tech_owner.trim(),
      risk_level: fields.risk_level,
      description: fields.description.trim(),
      model: fields.model.trim(),
      system_prompt: fields.system_prompt,
      model_call_run_limit: Math.max(1, Number(fields.model_call_run_limit) || 10),
      tool_call_run_limit: Math.max(1, Number(fields.tool_call_run_limit) || 20),
      no_progress_threshold: Math.max(0, Number(fields.no_progress_threshold) || 0),
      tools,
      skills,
    };
    delete next.eval_status;
    return next;
  };

  const handleSave = async () => {
    const nextErrors = validateFields(fields, mode);
    setLocalErrors(nextErrors);
    if (Object.keys(nextErrors).length > 0) return;
    const spec = buildSpec();
    await props.onSave(spec, expectedRevision ?? undefined);
  };

  const handleSaveAndChat = async () => {
    const nextErrors = validateFields(fields, mode);
    setLocalErrors(nextErrors);
    if (Object.keys(nextErrors).length > 0) return;
    const spec = buildSpec();
    const saved = await props.onSave(spec, expectedRevision ?? undefined);
    if (saved && props.onSaveAndChat) {
      await props.onSaveAndChat({ ...spec, agent_id: saved.agent_id }, saved.revision);
    }
  };

  const renderInput = (item: TextInputSpec) => {
    const errKey = Object.keys(errors).find((k) => k === item.key || k === item.key.replace(/_/g, '-')) ?? item.key;
    const errorText = errors[item.key] ?? errors[errKey];
    return (
      <div className="pa-form-field" key={item.key}>
        <label className="pa-field-label" htmlFor={`pa-field-${item.key}`}>{item.label}</label>
        <input
          id={`pa-field-${item.key}`}
          type={item.type ?? 'text'}
          min={item.min}
          className="pa-input"
          data-testid={item.testId}
          value={fields[item.key]}
          placeholder={item.placeholder}
          readOnly={readonly || (item.key === 'agent_id' && mode === 'edit')}
          onChange={(event) => update(item.key, event.target.value)}
        />
        {item.hint ? <div className="pa-field-hint">{item.hint}</div> : null}
        {errorText ? (
          <div className="pa-field-error" data-testid={`pa.agent.error.${fieldTestSuffix(errKey)}`}>{errorText}</div>
        ) : null}
      </div>
    );
  };

  return (
    <form
      className="pa-agent-form"
      onSubmit={(event) => {
        event.preventDefault();
        void handleSave();
      }}
    >
      {props.externalError ? (
        <div className="pa-error-banner" role="alert" data-testid="pa.agent.form-error">{props.externalError}</div>
      ) : null}

      <section className="pa-form-section">
        <h3 className="pa-form-section-title">基础信息</h3>
        <div className="pa-form-grid">
          <div className="pa-form-field">
            <label className="pa-field-label" htmlFor="pa-field-agent-id">智能体 ID</label>
            <input
              id="pa-field-agent-id"
              className="pa-input pa-mono"
              data-testid="pa.agent.field.agent-id"
              value={fields.agent_id}
              placeholder="例如 contract_reviewer"
              readOnly={mode === 'edit' || readonly}
              onChange={(event) => update('agent_id', event.target.value)}
            />
            <div className="pa-field-hint">小写字母开头，可含小写字母/数字/下划线/连字符，2–64 位</div>
            {errors.agent_id ? <div className="pa-field-error" data-testid="pa.agent.error.agent-id">{errors.agent_id}</div> : null}
          </div>
          <div className="pa-form-field">
            <label className="pa-field-label" htmlFor="pa-field-title">名称</label>
            <input
              id="pa-field-title"
              className="pa-input"
              data-testid="pa.agent.field.title"
              value={fields.title}
              placeholder="输入智能体显示名称"
              readOnly={readonly}
              onChange={(event) => update('title', event.target.value)}
            />
            {errors.title ? <div className="pa-field-error" data-testid="pa.agent.error.title">{errors.title}</div> : null}
          </div>
          {BASE_INPUTS.map((item) => renderInput(item))}
          <div className="pa-form-field">
            <label className="pa-field-label" htmlFor="pa-field-risk">风险等级</label>
            <select
              id="pa-field-risk"
              className="pa-input"
              data-testid="pa.agent.field.risk-level"
              value={fields.risk_level}
              disabled={readonly}
              onChange={(event) => update('risk_level', event.target.value)}
            >
              <option value="low">低风险</option>
              <option value="medium">中风险</option>
              <option value="high">高风险</option>
            </select>
          </div>
          <div className="pa-form-field pa-form-span-2">
            <label className="pa-field-label" htmlFor="pa-field-desc">描述</label>
            <input
              id="pa-field-desc"
              className="pa-input"
              data-testid="pa.agent.field.description"
              value={fields.description}
              placeholder="一句话说明智能体职责与边界（可选）"
              readOnly={readonly}
              onChange={(event) => update('description', event.target.value)}
            />
          </div>
        </div>
      </section>

      <section className="pa-form-section">
        <h3 className="pa-form-section-title">模型与系统提示词</h3>
        <div className="pa-model-field-wrap">
          {renderInput({ key: 'model', label: '模型', testId: 'pa.agent.field.model', hint: '未接入模型网关时可使用内置离线演示模型标识 offline-demo', placeholder: 'offline-demo' })}
          <label className="pa-field-hint" htmlFor="pa-agent-model-select">从模型列表快捷选择</label>
          <select
            id="pa-agent-model-select"
            className="pa-input pa-model-select"
            data-testid="pa.agent.model.select"
            aria-label="选择模型"
            disabled={readonly}
            value={modelOptions.some((opt) => opt.id === fields.model.trim()) ? fields.model.trim() : ''}
            onChange={(event) => {
              if (event.target.value) update('model', event.target.value);
            }}
          >
            <option value="">手动输入模型 ID 或从列表选择</option>
            {modelOptions.map((opt) => (
              <option key={opt.id} value={opt.id}>{opt.label}</option>
            ))}
          </select>
        </div>
        <div className="pa-form-field">
          <label className="pa-field-label" htmlFor="pa-field-prompt">系统提示词</label>
          <textarea
            id="pa-field-prompt"
            className="pa-textarea"
            rows={7}
            data-testid="pa.agent.field.system-prompt"
            value={fields.system_prompt}
            placeholder="描述智能体的角色、工作步骤、约束与输出要求"
            readOnly={readonly}
            onChange={(event) => update('system_prompt', event.target.value)}
          />
          {errors.system_prompt ? <div className="pa-field-error" data-testid="pa.agent.error.system-prompt">{errors.system_prompt}</div> : null}
        </div>
      </section>

      <section className="pa-form-section">
        <h3 className="pa-form-section-title">护栏限额</h3>
        <div className="pa-form-grid pa-form-grid-3">
          {LIMIT_INPUTS.map((item) => renderInput(item))}
        </div>
      </section>

      {props.bindingsVisible !== false ? (
        <section className="pa-form-section" data-testid="pa.agent.bindings-section">
          <h3 className="pa-form-section-title">工具与技能挂载</h3>
          <AgentBindingsEditor
            tools={tools}
            skills={skills}
            onChange={(t, s) => { setTools(t); setSkills(s); }}
            readonly={readonly}
            authFetch={props.authFetch}
          />
        </section>
      ) : null}

      <div className="pa-form-actions">
        <button
          type="submit"
          className="wf-btn wf-btn-primary"
          data-testid="pa.agent.save-draft"
          disabled={readonly || busy}
        >
          {busy ? '保存中…' : '保存草稿'}
        </button>
        <button
          type="button"
          className="wf-btn"
          data-testid="pa.agent.save-and-chat"
          disabled={readonly || busy}
          onClick={() => void handleSaveAndChat()}
        >
          保存并去测试对话
        </button>
        {props.onCancel ? (
          <button type="button" className="wf-btn" data-testid="pa.agent.cancel" disabled={busy} onClick={props.onCancel}>
            取消
          </button>
        ) : null}
      </div>
    </form>
  );
}
