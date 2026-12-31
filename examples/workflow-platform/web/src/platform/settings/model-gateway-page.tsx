import { useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError } from '../api-client';
import {
  getGatewayConfig,
  resetGatewayConfig,
  saveGatewayConfig,
  testGatewayConnection,
  type GatewayConfig,
  type GatewayConfigUpdate,
  type GatewayTestResult,
} from './model-gateway-api';

export interface ModelGatewayPageProps {
  authFetch?: typeof fetch;
  apiBase?: string;
}

const SOURCE_LABELS: Record<string, string> = {
  store: '页面配置（已保存到平台存储）',
  env: '环境变量（页面未保存配置）',
  none: '未配置',
};

function errorText(err: unknown, fallback: string): string {
  if (err instanceof PlatformApiError) return err.messageZh;
  if (err instanceof Error && err.message) return err.message;
  return fallback;
}

function parseModelsText(raw: string): string[] {
  return raw
    .split(/[,，\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function applyConfigToState(
  next: GatewayConfig,
  setters: {
    setConfig: (value: GatewayConfig) => void;
    setBaseUrl: (value: string) => void;
    setApiKey: (value: string) => void;
    setDefaultModel: (value: string) => void;
    setModelsText: (value: string) => void;
  },
): void {
  setters.setConfig(next);
  setters.setBaseUrl(next.base_url);
  setters.setApiKey('');
  setters.setDefaultModel(next.default_model);
  setters.setModelsText((next.models ?? []).filter((item) => item !== next.default_model).join(', '));
}

export function ModelGatewayPage(props: ModelGatewayPageProps) {
  const apiBase = props.apiBase ?? DEFAULT_API_BASE;
  const authFetch = props.authFetch;
  const [config, setConfig] = useState<GatewayConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [defaultModel, setDefaultModel] = useState('');
  const [modelsText, setModelsText] = useState('');
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [message, setMessage] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);
  const [testResult, setTestResult] = useState<GatewayTestResult | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    getGatewayConfig(apiBase, authFetch)
      .then((next) => {
        if (cancelled) return;
        applyConfigToState(next, { setConfig, setBaseUrl, setApiKey, setDefaultModel, setModelsText });
        setLoadError('');
      })
      .catch((err: unknown) => {
        if (!cancelled) setLoadError(errorText(err, '加载模型网关配置失败'));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, authFetch]);

  const canManage = Boolean(config?.can_manage);
  const busy = saving || testing || resetting;

  const handleSave = async () => {
    setMessage(null);
    setTestResult(null);
    const trimmedUrl = baseUrl.trim();
    if (!trimmedUrl) {
      setMessage({ kind: 'error', text: '请填写网关地址 base_url' });
      return;
    }
    if (!/^https?:\/\//i.test(trimmedUrl)) {
      setMessage({ kind: 'error', text: '网关地址必须是 http:// 或 https:// 开头的合法 URL' });
      return;
    }
    if (!config?.stored && !apiKey.trim()) {
      setMessage({
        kind: 'error',
        text: config?.env_configured ? '保存页面配置需重新填写网关 API Key' : '请填写网关 API Key',
      });
      return;
    }
    setSaving(true);
    try {
      const payload: GatewayConfigUpdate = {
        base_url: trimmedUrl,
        default_model: defaultModel.trim(),
        models: parseModelsText(modelsText),
      };
      if (apiKey.trim()) payload.api_key = apiKey.trim();
      const next = await saveGatewayConfig(payload, apiBase, authFetch);
      applyConfigToState(next, { setConfig, setBaseUrl, setApiKey, setDefaultModel, setModelsText });
      setMessage({ kind: 'ok', text: '配置已保存并立即生效' });
      window.dispatchEvent(new Event('pa:gateway-config-changed'));
    } catch (err: unknown) {
      setMessage({ kind: 'error', text: errorText(err, '保存模型网关配置失败') });
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    setMessage(null);
    setTestResult(null);
    setTesting(true);
    try {
      const result = await testGatewayConnection(defaultModel.trim() || undefined, apiBase, authFetch);
      setTestResult(result);
    } catch (err: unknown) {
      setMessage({ kind: 'error', text: errorText(err, '测试网关连接失败') });
    } finally {
      setTesting(false);
    }
  };

  const handleReset = async () => {
    setMessage(null);
    setTestResult(null);
    setResetting(true);
    try {
      const next = await resetGatewayConfig(apiBase, authFetch);
      applyConfigToState(next, { setConfig, setBaseUrl, setApiKey, setDefaultModel, setModelsText });
      setMessage({ kind: 'ok', text: '已清除页面配置，回退到环境变量或离线演示模型' });
      window.dispatchEvent(new Event('pa:gateway-config-changed'));
    } catch (err: unknown) {
      setMessage({ kind: 'error', text: errorText(err, '清除模型网关配置失败') });
    } finally {
      setResetting(false);
    }
  };

  const keyHint = config?.stored && config.has_api_key
    ? `已保存密钥 ${config.api_key_masked}；留空表示保持已保存密钥不变`
    : config?.env_configured
      ? '环境变量已提供密钥；保存页面配置需填写新的 API Key 以覆盖环境变量'
      : '密钥仅保存在后端配置存储，接口只返回掩码，不会回显明文';

  return (
    <div className="pa-module-page pa-gateway-page" data-testid="pa.view.model-gateway">
      <div className="pa-page-head">
        <div>
          <h2 className="pa-page-title">模型网关配置</h2>
          <p className="pa-page-subtitle">
            配置 OpenAI 兼容模型网关后，智能体可使用真实大模型；未配置时自动使用内置离线演示模型 offline-demo。
          </p>
        </div>
      </div>

      {loading ? (
        <div className="pa-empty-card" data-testid="pa.gateway.loading">正在加载模型网关配置…</div>
      ) : null}
      {loadError ? (
        <div className="pa-dlg-issues-server" role="alert" data-testid="pa.gateway.load-error">{loadError}</div>
      ) : null}

      {config ? (
        <>
          <div className="pa-form-section" data-testid="pa.gateway.status-card">
            <h3 className="pa-form-section-title">当前生效状态</h3>
            <div className="pa-gateway-status-grid">
              <div>
                <span className="pa-field-label">网关状态</span>
                <div
                  className={`pa-gateway-status-value ${config.effective.configured ? 'pa-gateway-status-ok' : 'pa-gateway-status-offline'}`}
                  data-testid="pa.gateway.effective-label"
                >
                  {config.effective.label}
                </div>
              </div>
              <div>
                <span className="pa-field-label">配置来源</span>
                <div className="pa-gateway-status-value" data-testid="pa.gateway.source">
                  {SOURCE_LABELS[config.source] ?? config.source}
                </div>
              </div>
              <div>
                <span className="pa-field-label">生效默认模型</span>
                <div className="pa-gateway-status-value pa-mono" data-testid="pa.gateway.effective-model">
                  {config.effective.default_model}
                </div>
              </div>
              {config.stored && config.updated_by ? (
                <div>
                  <span className="pa-field-label">最近修改</span>
                  <div className="pa-gateway-status-value" data-testid="pa.gateway.updated">
                    {config.updated_by}{config.updated_at ? ` · ${config.updated_at}` : ''}
                  </div>
                </div>
              ) : null}
            </div>
          </div>

          <div className="pa-form-section pa-agent-form" data-testid="pa.gateway.form">
            <h3 className="pa-form-section-title">网关参数</h3>
            {!canManage ? (
              <div className="pa-gateway-readonly" data-testid="pa.gateway.readonly">
                仅管理员 (admin 角色或本地默认全权限身份) 可修改模型网关配置，当前为只读查看。
              </div>
            ) : null}
            <div className="pa-form-grid">
              <label className="pa-form-field pa-form-span-2">
                <span className="pa-field-label">网关地址 base_url</span>
                <input
                  className="pa-input"
                  data-testid="pa.gateway.base-url"
                  value={baseUrl}
                  disabled={!canManage || busy}
                  onChange={(event) => setBaseUrl(event.target.value)}
                  placeholder="https://your-gateway/v1"
                />
                <span className="pa-gateway-field-hint">OpenAI 兼容网关地址，通常以 /v1 结尾</span>
              </label>
              <label className="pa-form-field pa-form-span-2">
                <span className="pa-field-label">API Key</span>
                <input
                  className="pa-input"
                  type="password"
                  autoComplete="new-password"
                  data-testid="pa.gateway.api-key"
                  value={apiKey}
                  disabled={!canManage || busy}
                  onChange={(event) => setApiKey(event.target.value)}
                  placeholder={config.stored && config.has_api_key ? '留空保持已保存密钥不变' : '请输入网关 API Key'}
                />
                <span className="pa-gateway-field-hint" data-testid="pa.gateway.api-key-hint">{keyHint}</span>
              </label>
              <label className="pa-form-field">
                <span className="pa-field-label">默认模型 ID</span>
                <input
                  className="pa-input"
                  data-testid="pa.gateway.default-model"
                  value={defaultModel}
                  disabled={!canManage || busy}
                  onChange={(event) => setDefaultModel(event.target.value)}
                  placeholder="intranet-model"
                />
              </label>
              <label className="pa-form-field">
                <span className="pa-field-label">其他模型 ID (逗号分隔)</span>
                <input
                  className="pa-input"
                  data-testid="pa.gateway.models"
                  value={modelsText}
                  disabled={!canManage || busy}
                  onChange={(event) => setModelsText(event.target.value)}
                  placeholder="qwen-72b, deepseek-r1"
                />
              </label>
            </div>
            <div className="pa-gateway-hint">
              提示: 智能体编辑页的模型下拉会显示 offline-demo 与此处配置的全部网关模型；未列出的模型 ID 也可在智能体表单中手动填写。
            </div>
            <div className="pa-form-actions">
              <button
                type="button"
                className="wf-btn wf-btn-primary"
                data-testid="pa.gateway.save"
                disabled={!canManage || busy}
                onClick={() => void handleSave()}
              >
                {saving ? '保存中…' : '保存配置'}
              </button>
              <button
                type="button"
                className="wf-btn"
                data-testid="pa.gateway.test"
                disabled={!canManage || busy}
                onClick={() => void handleTest()}
              >
                {testing ? '测试中…' : '测试连接'}
              </button>
              <button
                type="button"
                className="wf-btn"
                data-testid="pa.gateway.reset"
                disabled={!canManage || busy || !config.stored}
                onClick={() => void handleReset()}
              >
                {resetting ? '清除中…' : '清除页面配置'}
              </button>
            </div>
            {message ? (
              <div
                className={`pa-gateway-message ${message.kind === 'ok' ? 'pa-gateway-message-ok' : 'pa-gateway-message-error'}`}
                role={message.kind === 'error' ? 'alert' : 'status'}
                data-testid="pa.gateway.message"
              >
                {message.text}
              </div>
            ) : null}
            {testResult ? (
              <div
                className={`pa-gateway-message ${testResult.ok ? 'pa-gateway-message-ok' : 'pa-gateway-message-error'}`}
                data-testid="pa.gateway.test-result"
              >
                {testResult.ok
                  ? `连接成功 (${testResult.model}, ${testResult.latency_ms}ms)`
                  : `连接失败 (${testResult.model}, ${testResult.latency_ms}ms): ${testResult.message}`}
              </div>
            ) : null}
          </div>
        </>
      ) : null}
    </div>
  );
}
