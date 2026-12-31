import { useCallback, useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError } from '../api-client';
import { createAgentDraft, getAgent, getAgentDraft, saveAgentDraft } from '../api-agents';
import type { AgentDraft, AgentSpec, AgentVersion, SpecIssue } from '../types';
import { getAgentVersion, listAgentVersions } from './api-publish';
import { AgentPublishModal } from './agent-publish-modal';
import type { PublishResponse } from './api-publish';
import { PublishApprovalsPanel } from '../governance/publish-approvals-panel';
import { AgentStatusBadges, RiskBadge, statusBadgeLabel } from './agent-badges';
import { AgentForm } from './agent-form';
import { AgentDraftBindingsPanel } from './agent-bindings-editor';
import '../../styles/platform-publish.css';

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

const MEMORY_CARD = { title: '记忆与护栏策略', body: '记忆注入预算、场景记忆开关与人工审批节点配置将在后续版本开放；护栏限额已在配置表单中生效。' };

const VERSION_STATUS_ZH: Record<string, string> = { production: '生产', staging: '灰度', offline: '已下线' };

interface VersionsSectionProps {
  agentId: string;
  permissions: string[];
  authFetch: typeof fetch;
  reloadTick: number;
  onChanged: () => void;
}

function AgentVersionsSection({ agentId, permissions, authFetch, reloadTick, onChanged }: VersionsSectionProps) {
  const [versions, setVersions] = useState<AgentVersion[]>([]);
  const [selected, setSelected] = useState<AgentVersion | null>(null);
  const [copied, setCopied] = useState<number | null>(null);

  useEffect(() => {
    let cancelled = false;
    listAgentVersions(agentId, DEFAULT_API_BASE, authFetch)
      .then((rows) => { if (!cancelled) setVersions(rows); })
      .catch(() => { if (!cancelled) setVersions([]); });
    return () => { cancelled = true; };
  }, [agentId, authFetch, reloadTick]);

  const viewVersion = (version: number, fallback: AgentVersion) => {
    getAgentVersion(agentId, version, DEFAULT_API_BASE, authFetch)
      .then((row) => setSelected(row))
      .catch(() => setSelected(fallback));
  };

  const copySha = (version: number, sha: string) => {
    if (navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(sha).catch(() => undefined);
    }
    setCopied(version);
  };

  return (
    <div className="pa-info-card" data-testid="pa.versions.pane">
      <h3>版本记录</h3>
      {versions.length === 0 ? <div className="pa-empty-card">尚未发布版本</div> : null}
      <div data-testid="pa.versions.list">
        {versions.map((row) => {
          const fullSha = row.yaml_commit_sha || '';
          return (
            <div key={row.version} className="pa-pub-version-row" data-testid={`pa.versions.item.${row.version}`}>
              <div className="pa-pub-version-row-main">
                <strong>v{row.version}</strong>
                <span className={`pa-pub-status pa-pub-status-${row.status}`}>{VERSION_STATUS_ZH[row.status] ?? row.status}</span>
                <span>风险：{row.risk_level || 'low'}</span>
                <span title="配置 SHA-256">配置哈希 <code className="pa-pub-mono">{row.spec_sha256 ? row.spec_sha256.slice(0, 12) : '-'}</code></span>
                {fullSha ? (
                  <span>
                    Git 提交 <code className="pa-pub-mono" title={fullSha}>{fullSha.slice(0, 12)}</code>
                    <button type="button" className="wf-btn" data-testid={`pa.versions.copy-sha.${row.version}`} onClick={() => copySha(row.version, fullSha)}>
                      {copied === row.version ? '已复制' : '复制完整'}
                    </button>
                  </span>
                ) : <span>未启用 Git 载体</span>}
                <span>发布人：{row.published_by || '-'}</span>
                <span>时间：{row.created_at || '-'}</span>
              </div>
              <div className="pa-pub-version-note">
                变更说明：{row.change_note || '无'}
                <button type="button" className="wf-btn" data-testid={`pa.versions.view.${row.version}`} onClick={() => viewVersion(row.version, row)}>
                  查看冻结配置
                </button>
              </div>
            </div>
          );
        })}
      </div>
      {selected ? (
        <div className="pa-pub-spec-viewer" data-testid="pa.versions.spec-viewer">
          <div>版本 v{selected.version} 冻结配置（只读快照）</div>
          <pre>{JSON.stringify(selected.spec, null, 2)}</pre>
        </div>
      ) : null}
      <PublishApprovalsPanel agentId={agentId} permissions={permissions} authFetch={authFetch} onChanged={onChanged} />
    </div>
  );
}

interface ChatTabCardProps {
  agentId: string;
  draftRevision: number | null;
  latestVersion: number | null;
  authFetch: typeof fetch;
  onNavigateChat: (agentId: string) => void;
}

function ChatTabCard({ agentId, draftRevision, latestVersion, authFetch, onNavigateChat }: ChatTabCardProps) {
  const [versions, setVersions] = useState<AgentVersion[]>([]);
  const [selected, setSelected] = useState<string>(latestVersion != null ? `ver:${latestVersion}` : 'draft');

  useEffect(() => {
    let cancelled = false;
    listAgentVersions(agentId, DEFAULT_API_BASE, authFetch)
      .then((rows) => { if (!cancelled) setVersions(rows); })
      .catch(() => { if (!cancelled) setVersions([]); });
    return () => { cancelled = true; };
  }, [agentId, authFetch]);

  const goChat = () => {
    try {
      if (selected.startsWith('ver:')) {
        const v = Number(selected.slice(4));
        sessionStorage.setItem('pa.chat.focusAgentBinding', JSON.stringify({ agent_id: agentId, use_draft: false, agent_version: v }));
      } else {
        sessionStorage.setItem('pa.chat.focusAgentBinding', JSON.stringify({ agent_id: agentId, use_draft: true }));
      }
    } catch {
      // sessionStorage may be unavailable; navigation still proceeds.
    }
    onNavigateChat(agentId);
  };

  return (
    <div className="pa-info-card">
      <h3>测试对话</h3>
      <p>选择本次会话锁定的版本（创建后不可变），再前往对话工作台发起运行。</p>
      <label className="pa-pub-field" style={{ maxWidth: 320 }}>
        <span>会话绑定版本</span>
        <select data-testid="pa.agent.chat-version-select" value={selected} onChange={(e) => setSelected(e.target.value)}>
          <option value="draft">当前草稿（revision {draftRevision ?? 1}）</option>
          {versions.map((v) => (
            <option key={v.version} value={`ver:${v.version}`}>已发布 v{v.version}（{statusBadgeLabel(v.status)}）</option>
          ))}
        </select>
      </label>
      <div>
        <button type="button" className="wf-btn wf-btn-primary" data-testid="pa.agent.go-chat" onClick={goChat}>
          前往对话工作台
        </button>
      </div>
    </div>
  );
}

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
  const [publishOpen, setPublishOpen] = useState(false);
  const [versionsTick, setVersionsTick] = useState(0);
  const canEdit = permissions.includes('edit');
  const canPublish = permissions.includes('publish');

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

  const handlePublished = useCallback(async (res: PublishResponse) => {
    setVersionsTick((n) => n + 1);
    try {
      const detail = await getAgent(agentId, DEFAULT_API_BASE, authFetch);
      setTitle(detail.title || agentId);
      setLoaded((prev) => prev ? {
        ...prev,
        status: res.status || detail.status || prev.status,
        latestVersion: detail.latest_version ?? res.version ?? prev.latestVersion,
        riskLevel: detail.risk_level || prev.riskLevel,
      } : prev);
    } catch {
      // Version list reload still works via versionsTick even if detail refresh fails.
    }
    setNotice(res.published ? `已发布版本 v${res.version}` : '已提交发布审批待办');
  }, [agentId, authFetch]);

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
          <div>
            {loaded?.revision != null ? <span>草稿 revision {loaded.revision}</span> : <span>尚未保存草稿</span>}
            {loaded?.latestVersion != null ? <span> · 发布版 v{loaded.latestVersion}</span> : null}
          </div>
          <div className="pa-pub-head-actions">
            <button
              type="button"
              className="wf-btn wf-btn-primary"
              data-testid="pa.agent.publish-open"
              disabled={!canPublish}
              title={canPublish ? '提交上线' : '无发布权限 (需要 publish 权限)'}
              onClick={() => setPublishOpen(true)}
            >
              提交上线
            </button>
            {!canPublish ? <span className="pa-pub-perm-hint">无发布权限（需要 publish 权限）</span> : null}
          </div>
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
                <h3>{MEMORY_CARD.title}</h3>
                <p>{MEMORY_CARD.body}</p>
              </div>
            </div>
            <div className="pa-tab-pane" hidden={activeTab !== 'versions'}>
              {activeTab === 'versions' ? (
                <AgentVersionsSection
                  agentId={agentId}
                  permissions={permissions}
                  authFetch={authFetch}
                  reloadTick={versionsTick}
                  onChanged={() => setVersionsTick((n) => n + 1)}
                />
              ) : null}
            </div>
            <div className="pa-tab-pane" hidden={activeTab !== 'chat'}>
              {activeTab === 'chat' ? (
                <ChatTabCard
                  agentId={agentId}
                  draftRevision={loaded.revision}
                  latestVersion={loaded.latestVersion}
                  authFetch={authFetch}
                  onNavigateChat={onNavigateChat}
                />
              ) : null}
            </div>
          </>
        ) : null}
      </div>
      {publishOpen ? (
      <AgentPublishModal
        agentId={agentId}
        open
        currentRevision={loaded?.revision ?? null}
        onClose={() => setPublishOpen(false)}
        onPublished={handlePublished}
        authFetch={authFetch}
      />
      ) : null}
    </div>
  );
}
