import { useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import type { SpecIssue } from '../types';
import { createHttpTool, extractApiErrorInfo, type ToolListItem } from './api-tools';

const CRED_REF_RE = /^env:[A-Z][A-Z0-9_]{1,63}$/;
const PARAM_TYPES = ['string', 'number', 'integer', 'boolean'];
const CRED_HINT_OK = '仅保存环境变量引用，运行时由服务端注入，不落明文';
const CRED_HINT_BAD = '格式须为空或 env:VAR_NAME（大写字母开头的大写字母/数字/下划线）';

interface ParamRow {
  name: string;
  type: string;
  required: boolean;
}

export interface ToolFormProps {
  onClose: () => void;
  onCreated: (tool: ToolListItem) => void;
  apiBase?: string;
  authFetch?: typeof fetch;
}

export function ToolForm({ onClose, onCreated, apiBase = DEFAULT_API_BASE, authFetch }: ToolFormProps) {
  const [toolId, setToolId] = useState('');
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [method, setMethod] = useState('GET');
  const [url, setUrl] = useState('');
  const [timeoutSec, setTimeoutSec] = useState('30');
  const [params, setParams] = useState<ParamRow[]>([{ name: '', type: 'string', required: false }]);
  const [credentialRef, setCredentialRef] = useState('');
  const [busy, setBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [issues, setIssues] = useState<SpecIssue[]>([]);

  const credBad = Boolean(credentialRef.trim()) && !CRED_REF_RE.test(credentialRef.trim());

  const updateParam = (index: number, patch: Partial<ParamRow>) => {
    setParams((prev) => prev.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  };

  const buildInputSchema = (): Record<string, unknown> => {
    const properties: Record<string, { type: string }> = {};
    const required: string[] = [];
    for (const row of params) {
      const key = row.name.trim();
      if (!key) continue;
      properties[key] = { type: row.type };
      if (row.required) required.push(key);
    }
    return { type: 'object', properties, required };
  };

  const handleSubmit = async () => {
    setErrorMsg(null);
    setIssues([]);
    if (credBad) {
      setErrorMsg(CRED_HINT_BAD);
      return;
    }
    if (!url.trim()) {
      setErrorMsg('URL 不能为空');
      return;
    }
    setBusy(true);
    try {
      const created = await createHttpTool(
        {
          tool_id: toolId.trim() || undefined,
          name: name.trim() || toolId.trim() || 'HTTP 工具',
          description: description.trim(),
          method,
          url: url.trim(),
          timeout_seconds: Number(timeoutSec) || 30,
          input_schema: buildInputSchema(),
          credential_ref: credentialRef.trim(),
        },
        apiBase,
        authFetch,
      );
      onCreated(created);
    } catch (err) {
      const info = extractApiErrorInfo(err);
      setErrorMsg(info.messageZh || '登记工具失败');
      setIssues(info.issues);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="pa-info-card pa-tool-form-card" data-testid="pa.tools.form">
      <h3 className="pa-form-section-title">新建 HTTP 工具</h3>
      {errorMsg ? (
        <div className="pa-error-banner" role="alert" data-testid="pa.tools.form-error">
          <div>{errorMsg}</div>
          {issues.length > 0 ? (
            <ul className="pa-issue-list">
              {issues.map((issue, idx) => (
                <li key={`${issue.field}-${idx}`} data-testid="pa.tools.field-error">
                  {issue.field ? `${issue.field}: ` : ''}{issue.message_zh}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}

      <div className="pa-form-grid">
        <div className="pa-form-field">
          <label className="pa-field-label">工具 ID</label>
          <input
            className="pa-input"
            data-testid="pa.tools.form.tool-id"
            value={toolId}
            placeholder="留空自动生成，如 weather_query"
            onChange={(e) => setToolId(e.target.value)}
          />
        </div>
        <div className="pa-form-field">
          <label className="pa-field-label">名称</label>
          <input className="pa-input" data-testid="pa.tools.form.name" value={name} onChange={(e) => setName(e.target.value)} />
        </div>
        <div className="pa-form-field pa-form-span-2">
          <label className="pa-field-label">描述</label>
          <input
            className="pa-input"
            data-testid="pa.tools.form.description"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </div>
        <div className="pa-form-field">
          <label className="pa-field-label">请求方法</label>
          <select className="pa-input" data-testid="pa.tools.form.method" value={method} onChange={(e) => setMethod(e.target.value)}>
            {['GET', 'POST', 'PUT', 'DELETE', 'PATCH'].map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </div>
        <div className="pa-form-field">
          <label className="pa-field-label">超时秒数（≤60）</label>
          <input
            type="number"
            className="pa-input"
            data-testid="pa.tools.form.timeout"
            value={timeoutSec}
            onChange={(e) => setTimeoutSec(e.target.value)}
          />
        </div>
        <div className="pa-form-field pa-form-span-2">
          <label className="pa-field-label">请求 URL</label>
          <input
            className="pa-input"
            data-testid="pa.tools.form.url"
            value={url}
            placeholder="支持 {param} 占位符；禁止云元数据与非白名单回环地址"
            onChange={(e) => setUrl(e.target.value)}
          />
        </div>
      </div>

      <div className="pa-form-field">
        <div className="pa-field-label">业务入参字段</div>
        {params.map((row, i) => (
          <div className="pa-param-row" key={i}>
            <input
              className="pa-input"
              data-testid={`pa.tools.param.name.${i}`}
              value={row.name}
              placeholder="参数名"
              onChange={(e) => updateParam(i, { name: e.target.value })}
            />
            <select
              className="pa-input"
              data-testid={`pa.tools.param.type.${i}`}
              value={row.type}
              onChange={(e) => updateParam(i, { type: e.target.value })}
            >
              {PARAM_TYPES.map((t) => (
                <option key={t} value={t}>{t}</option>
              ))}
            </select>
            <label className="pa-checkbox-inline">
              <input
                type="checkbox"
                data-testid={`pa.tools.param.required.${i}`}
                checked={row.required}
                onChange={(e) => updateParam(i, { required: e.target.checked })}
              />
              必填
            </label>
            <button
              type="button"
              className="wf-btn"
              data-testid={`pa.tools.param.remove.${i}`}
              onClick={() => setParams((prev) => prev.filter((_, idx) => idx !== i))}
            >
              删除
            </button>
          </div>
        ))}
        <button
          type="button"
          className="wf-btn"
          data-testid="pa.tools.param.add"
          onClick={() => setParams((prev) => [...prev, { name: '', type: 'string', required: false }])}
        >
          添加参数
        </button>
      </div>

      <div className="pa-form-field">
        <label className="pa-field-label">凭据引用（credential_ref）</label>
        <input
          className="pa-input"
          data-testid="pa.tools.form.credential-ref"
          value={credentialRef}
          placeholder="如 env:MY_API_TOKEN，可留空"
          onChange={(e) => setCredentialRef(e.target.value)}
        />
        <div
          className={credBad ? 'pa-field-error' : 'pa-field-hint pa-cred-hint-ok'}
          data-testid="pa.tools.credential-hint"
        >
          {credBad ? CRED_HINT_BAD : CRED_HINT_OK}
        </div>
      </div>

      <div className="pa-form-actions">
        <button type="button" className="wf-btn wf-btn-primary" data-testid="pa.tools.form.submit" disabled={busy} onClick={() => void handleSubmit()}>
          {busy ? '登记中…' : '登记工具版本'}
        </button>
        <button type="button" className="wf-btn" data-testid="pa.tools.form.cancel" onClick={onClose}>取消</button>
      </div>
    </div>
  );
}
