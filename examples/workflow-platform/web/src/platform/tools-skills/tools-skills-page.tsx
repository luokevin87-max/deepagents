import { useCallback, useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { useIdentityState } from '../../workflow-designer/use-identity-state';
import type { IdentitySelection } from '../../identity';
import { PlatformApiError } from '../api-client';
import { getSkill, listSkills, type SkillListItem } from './api-skills';
import { listTools, testTool, type ToolListItem } from './api-tools';
import { SkillEditor } from './skill-editor';
import { ToolForm } from './tool-form';

export interface ToolsSkillsPageProps {
  identity?: IdentitySelection;
  authFetch?: typeof fetch;
  permissions?: string[];
  apiBase?: string;
}

function sampleValue(prop: unknown): unknown {
  const type = prop && typeof prop === 'object' && 'type' in prop ? String((prop as { type?: unknown }).type) : 'string';
  if (type === 'number' || type === 'integer') return 0;
  if (type === 'boolean') return false;
  if (type === 'array') return [];
  if (type === 'object') return {};
  return '';
}

function sampleArgsJson(tool: ToolListItem): string {
  const props = (tool.input_schema?.properties ?? {}) as Record<string, unknown>;
  const out: Record<string, unknown> = {};
  for (const [key, spec] of Object.entries(props)) out[key] = sampleValue(spec);
  return JSON.stringify(out, null, 2);
}

function ToolCard({ tool, canRun, onOpenTest }: { tool: ToolListItem; canRun: boolean; onOpenTest: (t: ToolListItem) => void }) {
  const spec = tool.spec ?? {};
  const method = typeof spec.method === 'string' ? spec.method : 'GET';
  const url = typeof spec.url === 'string' ? spec.url : '';
  const props = (tool.input_schema?.properties ?? {}) as Record<string, { type?: unknown }>;
  const paramsText = Object.entries(props).map(([k, v]) => `${k} (${String(v?.type ?? 'string')})`).join(', ') || '无入参';
  return (
    <div className="pa-info-card pa-tool-card" data-testid={`pa.tools.card.${tool.tool_id}`}>
      <div className="pa-domain-tag">{tool.origin === 'builtin' ? '内置离线工具' : 'HTTP 工具'}</div>
      <h3>{tool.name} <span className="pa-version-badge">v{tool.version}</span></h3>
      <div className="pa-mono pa-card-subline">{tool.tool_id}</div>
      {tool.kind === 'http' ? (
        <div className="pa-card-body-line"><strong>{method}</strong> <span className="pa-mono">{url}</span></div>
      ) : null}
      <div className="pa-card-body-line">入参：{paramsText}</div>
      <div className="pa-card-body-line">凭据引用：<span className="pa-mono">{tool.credential_ref ? tool.credential_ref : '无需凭据'}</span></div>
      <div className="pa-form-actions">
        <button
          type="button"
          className="wf-btn"
          data-testid={`pa.tools.test-open.${tool.tool_id}`}
          disabled={!canRun}
          onClick={() => onOpenTest(tool)}
        >
          测试调用
        </button>
      </div>
    </div>
  );
}

export function ToolsSkillsPage(props: ToolsSkillsPageProps) {
  const fallback = useIdentityState();
  const authFetch = props.authFetch ?? fallback.authFetch;
  const permissions = props.permissions ?? fallback.permissions;
  const apiBase = props.apiBase ?? DEFAULT_API_BASE;
  const canEdit = permissions.includes('edit');
  const canRun = permissions.includes('run');

  const [tab, setTab] = useState<'tools' | 'skills'>('tools');
  const [tools, setTools] = useState<ToolListItem[]>([]);
  const [skills, setSkills] = useState<SkillListItem[]>([]);
  const [detailMap, setDetailMap] = useState<Record<string, SkillListItem>>({});
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [showForm, setShowForm] = useState(false);
  const [testTarget, setTestTarget] = useState<ToolListItem | null>(null);
  const [testArgs, setTestArgs] = useState('{}');
  const [testResult, setTestResult] = useState<string | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [editorSkill, setEditorSkill] = useState<SkillListItem | null>(null);
  const [resetToken, setResetToken] = useState(0);

  const loadTools = useCallback(async () => {
    const list = await listTools(undefined, apiBase, authFetch);
    setTools(list.filter((t) => !t.tool_id.toLowerCase().includes('invoice')));
  }, [apiBase, authFetch]);

  const loadSkills = useCallback(async () => {
    const list = await listSkills(apiBase, authFetch);
    setSkills(list);
  }, [apiBase, authFetch]);

  useEffect(() => {
    let cancelled = false;
    Promise.all([loadTools(), loadSkills()]).catch((err: unknown) => {
      if (!cancelled) setLoadError(err instanceof PlatformApiError ? err.messageZh : '加载工具与技能列表失败');
    });
    return () => {
      cancelled = true;
    };
  }, [loadTools, loadSkills]);

  const openTest = (tool: ToolListItem) => {
    setTestTarget(tool);
    setTestArgs(sampleArgsJson(tool));
    setTestResult(null);
    setTestError(null);
  };

  const runTest = async () => {
    if (!testTarget) return;
    setTestResult(null);
    setTestError(null);
    let parsed: unknown;
    try {
      parsed = JSON.parse(testArgs);
    } catch {
      setTestError('入参 JSON 格式错误，请检查引号与逗号');
      return;
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      setTestError('入参 JSON 必须为对象（{}）');
      return;
    }
    try {
      const data = await testTool(testTarget.tool_id, parsed as Record<string, unknown>, testTarget.version, apiBase, authFetch);
      setTestResult(JSON.stringify(data.result !== undefined ? data.result : data, null, 2));
    } catch (err) {
      setTestError(err instanceof PlatformApiError ? err.messageZh : err instanceof Error ? err.message : '测试调用失败');
    }
  };

  const switchSkillVersion = async (item: SkillListItem, version: number) => {
    try {
      const detail = await getSkill(item.skill_id, version, apiBase, authFetch);
      setDetailMap((prev) => ({ ...prev, [item.skill_id]: { ...detail, available_versions: item.available_versions } }));
    } catch (err) {
      setLoadError(err instanceof PlatformApiError ? err.messageZh : '加载历史版本失败');
    }
  };

  return (
    <div className="pa-module-page" data-testid="pa.view.tools-skills">
      <header className="pa-page-head">
        <div>
          <h2 className="pa-page-title">工具与技能中心</h2>
          <p className="pa-page-subtitle">统一管理平台可调用的 HTTP 工具定义与版本化技能包。</p>
        </div>
      </header>

      <div className="pa-tabs" role="tablist" aria-label="工具与技能标签">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'tools'}
          className={`pa-tab-btn${tab === 'tools' ? ' pa-tab-btn-active' : ''}`}
          data-testid="pa.ts.tab.tools"
          onClick={() => setTab('tools')}
        >
          工具
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'skills'}
          className={`pa-tab-btn${tab === 'skills' ? ' pa-tab-btn-active' : ''}`}
          data-testid="pa.ts.tab.skills"
          onClick={() => setTab('skills')}
        >
          技能
        </button>
      </div>

      {loadError ? <div className="pa-error-banner" role="alert">{loadError}</div> : null}
      {notice ? <div className="pa-notice-banner" data-testid="pa.tools.notice">{notice}</div> : null}

      {tab === 'tools' ? (
        <div className="pa-tab-pane" data-testid="pa.ts.pane.tools">
          <div className="pa-form-actions">
            <button
              type="button"
              className="wf-btn wf-btn-primary"
              data-testid="pa.tools.create"
              disabled={!canEdit}
              onClick={() => setShowForm((v) => !v)}
            >
              新建 HTTP 工具
            </button>
          </div>
          {showForm ? (
            <ToolForm
              apiBase={apiBase}
              authFetch={authFetch}
              onClose={() => setShowForm(false)}
              onCreated={(created) => {
                setShowForm(false);
                setNotice(`已登记工具 ${created.name}（${created.tool_id} v${created.version}）`);
                void loadTools().catch(() => undefined);
              }}
            />
          ) : null}
          <div className="pa-tool-grid">
            {tools.map((tool) => (
              <ToolCard key={`${tool.tool_id}-${tool.version}`} tool={tool} canRun={canRun} onOpenTest={openTest} />
            ))}
          </div>
          {testTarget ? (
            <div className="pa-info-card pa-test-panel" data-testid="pa.tools.test-panel">
              <h3>测试调用：{testTarget.name}（v{testTarget.version}）</h3>
              <div className="pa-form-field">
                <label className="pa-field-label">业务入参 JSON</label>
                <textarea className="pa-textarea pa-mono" rows={6} data-testid="pa.tools.test-args" value={testArgs} onChange={(e) => setTestArgs(e.target.value)} />
              </div>
              <div className="pa-form-actions">
                <button type="button" className="wf-btn wf-btn-primary" data-testid="pa.tools.test-run" onClick={() => void runTest()}>运行测试</button>
                <button type="button" className="wf-btn" onClick={() => setTestTarget(null)}>关闭</button>
              </div>
              {testError ? <div className="pa-error-banner" role="alert" data-testid="pa.tools.test-error">{testError}</div> : null}
              {testResult !== null ? <pre className="pa-test-result" data-testid="pa.tools.test-result">{testResult}</pre> : null}
            </div>
          ) : null}
        </div>
      ) : (
        <div className="pa-tab-pane" data-testid="pa.ts.pane.skills">
          <div className="pa-form-actions">
            <button
              type="button"
              className="wf-btn wf-btn-primary"
              data-testid="pa.skills.create"
              onClick={() => {
                setEditorSkill(null);
                setResetToken((n) => n + 1);
              }}
            >
              新建技能包
            </button>
          </div>
          <div className="pa-tool-grid">
            {skills.map((item) => {
              const shown = detailMap[item.skill_id] ?? item;
              return (
                <div className="pa-info-card" key={item.skill_id} data-testid={`pa.skills.card.${item.skill_id}`}>
                  <div className="pa-domain-tag">技能包</div>
                  <h3>{shown.name} <span className="pa-version-badge">v{shown.version}</span></h3>
                  <div className="pa-mono pa-card-subline">{shown.skill_id}</div>
                  <p>{shown.description}</p>
                  <div className="pa-field-hint">文件清单：{Object.keys(shown.files).join(', ')}</div>
                  <div className="pa-skill-card-actions">
                    <select
                      className="pa-input"
                      data-testid={`pa.skills.version-select.${shown.skill_id}`}
                      value={shown.version}
                      onChange={(e) => void switchSkillVersion(item, Number(e.target.value))}
                    >
                      {(shown.available_versions ?? [shown.version]).map((v) => (
                        <option key={v} value={v}>v{v}</option>
                      ))}
                    </select>
                    <button
                      type="button"
                      className="wf-btn"
                      data-testid={`pa.skills.edit.${shown.skill_id}`}
                      onClick={() => setEditorSkill({ ...shown })}
                    >
                      编辑/查看
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
          <SkillEditor
            skill={editorSkill}
            resetToken={resetToken}
            canEdit={canEdit}
            apiBase={apiBase}
            authFetch={authFetch}
            onSaved={(saved) => {
              const versions = editorSkill?.available_versions
                ? [saved.version, ...editorSkill.available_versions.filter((v) => v !== saved.version)].sort((a, b) => b - a)
                : [saved.version];
              const merged: SkillListItem = { ...saved, available_versions: versions };
              setEditorSkill(merged);
              setDetailMap((prev) => ({ ...prev, [saved.skill_id]: merged }));
              void loadSkills().catch(() => undefined);
            }}
          />
        </div>
      )}
    </div>
  );
}
