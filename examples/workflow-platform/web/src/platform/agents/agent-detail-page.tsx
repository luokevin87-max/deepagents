import { useCallback, useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError } from '../api-client';
import { createAgentDraft, getAgent, getAgentDraft, saveAgentDraft } from '../api-agents';
import type { AgentDraft, AgentSpec, SpecIssue } from '../types';
import { AgentStatusBadges, RiskBadge } from './agent-badges';
import { AgentForm } from './agent-form';
import { AgentDraftBindingsPanel } from './agent-bindings-editor';

export interface AgentDetailPageProps {
  agentId: string;
  authFetch: typeof fetch;
  permissions: string[];
  onBack: () => void;
  onNavigateChat: (agentId: string) => void;
}

type DetailTab = 'config' | 'bindings' | 'memory' | 'versions' | 'chat';

const TABS: Array<{ key: DetailTab; label: string; testId: string }> = [
  { key: 'config', label: '配置', testId: 'pa.agent.tab.config' },
  { key: 'bindings', label: '工具与技能', testId: 'pa.agent.tab.bindings' },
  { key: 'memory', label: '记忆与护栏', testId: 'pa.agent.tab.memory' },
  { key: 'versions', label: '版本记录', testId: 'pa.agent.tab.versions' },
  { key: 'chat', label: '测试对话', testId: 'pa.agent.tab.chat' },
];

const SKELETON_COPY: Record<Exclude<DetailTab, 'config' | 'chat' | 'bindings'>, { title: string; body: string }> = {
  memory: { title: '记忆与护栏策略', body: '记忆注入预算、场景记忆开关与人工审批节点配置将在后续版本开放；护栏限额已在配置表单中生效。' },
  versions: { title: '版本记录', body: '发布后的不可变版本快照与灰度/生产生命周期记录将在发布模块接入后展示。' },
};

interface LoadedDraftState {
  formSpec: AgentSpec;
  revision: number | null;
  hasDraft: boolean;
  status: string;
  latestVersion: number | null;
  riskLevel: string;
}

function stateFromDetail(
  detail: { title: string; domain?: string; status: string; risk_level?: string; latest_version?: number; draft: AgentDraft | null; spec: AgentSpec },
  fetchedDraft: AgentDraft | null,
): LoadedDraftState {
  const draft = detail.draft ?? fetchedDraft;
  return {
    formSpec: draft ? draft.spec : detail.spec,
    revision: draft ? draft.revision : null,
    hasDraft: Boolean(draft),
    status: draft && detail.status === 'draft' ? 'draft' : detail.status || 'draft',
    latestVersion: detail.latest_version ?? null,
    riskLevel: detail.risk_level || 'low',
  };
}

export function AgentDetailPage({ agentId, authFetch, permissions, onBack, onNavigateChat }: AgentDetailPageProps) {
  const [loaded, setLoaded] = useState<LoadedDraftState | null>(null);
  const [title, setTitle] = useState(agentId);
  const [activeTab, setActiveTab] = useState<DetailTab>('config');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [issues, setIssues] = useState<SpecIssue[]>([]);
  const [conflict, setConflict] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [formResetTick, setFormResetTick] = useState(0);
  const canEdit = permissions.includes('edit');

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setLoaded(null);
    setConflict(null);
    setErrorBanner(null);
    setNotice(null);
    setActiveTab('config');

    const run = async () => {
      try {
        const detail = await getAgent(agentId, DEFAULT_API_BASE, authFetch);
        let draft = detail.draft;
        if (!draft) {
          draft = await getAgentDraft(agentId, DEFAULT_API_BASE, authFetch).catch(() => null);
        }
        if (cancelled) return;
        setTitle(detail.title || agentId);
        setLoaded(stateFromDetail(detail, draft));
      } catch (err) {
        if (!cancelled) setErrorBanner(err instanceof Error ? err.message : '加载智能体详情失败');
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    void run();
    return () => {
      cancelled = true;
    };
  }, [agentId, authFetch]);

  const handleSave = useCallback(async (spec: AgentSpec): Promise<AgentDraft | null> => {
    setBusy(true);
    setConflict(null);
    setErrorBanner(null);
    setFormError(null);
    setIssues([]);
    setNotice(null);
    try {
      const cleanSpec: AgentSpec = { ...spec, agent_id: agentId };
      const saved = loaded?.hasDraft && loaded.revision != null
        ? await saveAgentDraft(agentId, cleanSpec, loaded.revision, DEFAULT_API_BASE, authFetch)
        : await createAgentDraft(cleanSpec, DEFAULT_API_BASE, authFetch);
      setLoaded((prev) => ({
        formSpec: saved.spec,
        revision: saved.revision,
        hasDraft: true,
        status: prev?.status && prev.status !== 'draft' ? prev.status : 'draft',
        latestVersion: prev?.latestVersion ?? null,
        riskLevel: saved.spec.risk_level || 'low',
      }));
      setNotice(`草稿已保存（revision ${saved.revision}）`);
      return saved;
    } catch (err) {
      if (err instanceof PlatformApiError) {
        if (err.status === 409) {
          setConflict(err.messageZh || '草稿已被他人修改，请重新加载最新草稿');
        } else if (err.status === 422) {
          setIssues(err.issues);
          setFormError(err.messageZh);
        } else {
          setErrorBanner(err.messageZh);
        }
      } else {
        setErrorBanner(err instanceof Error ? err.message : '保存失败，请重试');
      }
      return null;
    } finally {
      setBusy(false);
    }
  }, [agentId, authFetch, loaded?.hasDraft, loaded?.revision]);

  const handleReloadDraft = async () => {
    setBusy(true);
    try {
      const draft = await getAgentDraft(agentId, DEFAULT_API_BASE, authFetch);
      setLoaded((prev) => ({
        formSpec: { ...draft.spec },
        revision: draft.revision,
        hasDraft: true,
        status: prev?.status && prev.status !== 'draft' ? prev.status : 'draft',
        latestVersion: prev?.latestVersion ?? null,
        riskLevel: draft.spec.risk_level || prev?.riskLevel || 'low',
      }));
      setTitle(draft.spec.title || agentId);
      setConflict(null);
      setFormResetTick((n) => n + 1);
      setFormError(null);
      setIssues([]);
      setErrorBanner(null);
      setNotice(`已重新加载最新草稿（revision ${draft.revision}）`);
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : '重新加载草稿失败');
    } finally {
      setBusy(false);
    }
  };

  const status = loaded?.status ?? 'draft';

  return (
    <div className="pa-detail-page" data-testid="pa.view.agent-detail">
      <header className="pa-detail-head">
        <div className="pa-detail-head-left">
          <button type="button" className="wf-btn" data-testid="pa.agent.back" onClick={onBack}>返回列表</button>
          <div>
            <div className="pa-detail-title-row">
              <h2 className="pa-page-title">{title}</h2>
              <AgentStatusBadges status={status} latestVersion={loaded?.latestVersion} draftRevision={loaded?.revision} />
              <RiskBadge level={loaded?.riskLevel} />
            </div>
            <div className="pa-detail-subline pa-mono">{agentId}</div>
          </div>
        </div>
        <div className="pa-detail-lock-info">
          {loaded?.revision != null ? <span>草稿 revision {loaded.revision}</span> : <span>尚未保存草稿</span>}
          {loaded?.latestVersion != null ? <span> · 发布版 v{loaded.latestVersion}</span> : null}
        </div>
      </header>

      {notice ? <div className="pa-notice-banner" data-testid="pa.agent.notice">{notice}</div> : null}
      {errorBanner ? <div className="pa-error-banner" role="alert" data-testid="pa.agent.error-banner">{errorBanner}</div> : null}
      {conflict ? (
        <div className="pa-conflict-banner" role="alert" data-testid="pa.agent.conflict">
          <div>
            <strong>草稿已被他人修改</strong>
            <p>{conflict}</p>
          </div>
          <button
            type="button"
            className="wf-btn wf-btn-primary"
            data-testid="pa.agent.reload-draft"
            disabled={busy}
            onClick={() => void handleReloadDraft()}
          >
            重新加载最新草稿
          </button>
        </div>
      ) : null}

      <div className="pa-tabs" role="tablist" aria-label="智能体详情标签">
        {TABS.map((tab) => (
          <button
            key={tab.key}
            type="button"
            role="tab"
            aria-selected={activeTab === tab.key}
            className={`pa-tab-btn${activeTab === tab.key ? ' pa-tab-btn-active' : ''}`}
            data-testid={tab.testId}
            onClick={() => setActiveTab(tab.key)}
          >
            {tab.label}
          </button>
        ))}
      </div>

      <div className="pa-detail-body">
        {loading ? <div className="pa-empty-card">正在加载草稿配置…</div> : null}
        {!loading && loaded ? (
          <>
            <div className="pa-tab-pane" hidden={activeTab !== 'config'}>
              <AgentForm
                key={`${agentId}:${formResetTick}`}
                mode="edit"
                initialSpec={loaded.formSpec}
                expectedRevision={loaded.revision}
                readonly={!canEdit}
                busy={busy}
                onSave={handleSave}
                onSaveAndChat={() => {
                  onNavigateChat(agentId);
                }}
                externalIssues={issues}
                externalError={formError}
                authFetch={authFetch}
                bindingsVisible={activeTab === 'config'}
              />
            </div>
            <div className="pa-tab-pane" hidden={activeTab !== 'bindings'}>
              {activeTab === 'bindings' ? (
              <AgentDraftBindingsPanel
                agentId={agentId}
                initialSpec={loaded.formSpec}
                revision={loaded.revision}
                hasDraft={loaded.hasDraft}
                readonly={!canEdit}
                authFetch={authFetch}
                onSaved={(spec, rev) => {
                  setLoaded((prev) => (prev ? { ...prev, formSpec: spec, revision: rev, hasDraft: true } : prev));
                  setNotice(`绑定已保存（revision ${rev}）`);
                }}
              />
              ) : null}
            </div>
            <div className="pa-tab-pane" hidden={activeTab !== 'memory'}>
              <div className="pa-info-card">
                <h3>{SKELETON_COPY.memory.title}</h3>
                <p>{SKELETON_COPY.memory.body}</p>
              </div>
            </div>
            <div className="pa-tab-pane" hidden={activeTab !== 'versions'}>
              <div className="pa-info-card">
                <h3>{SKELETON_COPY.versions.title}</h3>
                <p>{SKELETON_COPY.versions.body}</p>
              </div>
            </div>
            <div className="pa-tab-pane" hidden={activeTab !== 'chat'}>
              <div className="pa-info-card">
                <h3>测试对话</h3>
                <p>先保存最新草稿，再前往对话工作台使用草稿快照发起试运行。</p>
                <button
                  type="button"
                  className="wf-btn wf-btn-primary"
                  data-testid="pa.agent.go-chat"
                  onClick={() => onNavigateChat(agentId)}
                >
                  前往对话工作台
                </button>
              </div>
            </div>
          </>
        ) : null}
      </div>
    </div>
  );
}
