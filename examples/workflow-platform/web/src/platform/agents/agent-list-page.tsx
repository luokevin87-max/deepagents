import { useCallback, useEffect, useMemo, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError } from '../api-client';
import { createAgentDraft, listAgents } from '../api-agents';
import type { AgentDraft, AgentSpec, AgentSummary, SpecIssue } from '../types';
import { AgentStatusBadges, RiskBadge } from './agent-badges';
import { AgentForm } from './agent-form';

export interface AgentListPageProps {
  onOpenAgent: (agentId: string) => void;
  authFetch: typeof fetch;
  permissions: string[];
  visible?: boolean;
}

const EMPTY_SPEC: AgentSpec = {
  agent_id: '',
  title: '',
  domain: '',
  business_owner: '',
  tech_owner: '',
  risk_level: 'low',
  description: '',
  model: 'offline-demo',
  system_prompt: '',
  model_call_run_limit: 10,
  tool_call_run_limit: 20,
  no_progress_threshold: 3,
};

function ownerText(agent: AgentSummary): string {
  if (agent.business_owner || agent.tech_owner) {
    return [
      agent.business_owner ? `业务 ${agent.business_owner}` : '',
      agent.tech_owner ? `技术 ${agent.tech_owner}` : '',
    ].filter(Boolean).join(' · ');
  }
  return agent.owner || '未指定';
}

function matchesFilter(agent: AgentSummary, keyword: string, status: string, domain: string): boolean {
  const kw = keyword.trim().toLowerCase();
  if (kw) {
    const haystack = `${agent.title} ${agent.agent_id} ${agent.model ?? ''}`.toLowerCase();
    if (!haystack.includes(kw)) return false;
  }
  if (status === 'draft') {
    if (agent.status !== 'draft' && agent.draft_revision == null) return false;
  } else if (status !== 'all' && agent.status !== status) {
    return false;
  }
  if (domain !== 'all' && (agent.domain ?? '') !== domain) return false;
  return true;
}

interface CreateDialogProps {
  authFetch: typeof fetch;
  onClose: () => void;
  onCreated: (draft: AgentDraft) => Promise<void>;
}

function CreateAgentDialog({ authFetch, onClose, onCreated }: CreateDialogProps) {
  const [busy, setBusy] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [issues, setIssues] = useState<SpecIssue[]>([]);

  const handleSave = async (spec: AgentSpec): Promise<AgentDraft | null> => {
    setBusy(true);
    setErrorText(null);
    setIssues([]);
    try {
      const saved = await createAgentDraft(spec, DEFAULT_API_BASE, authFetch);
      await onCreated(saved);
      return saved;
    } catch (err) {
      if (err instanceof PlatformApiError) {
        setIssues(err.issues);
        setErrorText(err.status === 409 ? `草稿已存在或冲突：${err.messageZh}` : err.messageZh);
      } else {
        setErrorText(err instanceof Error ? err.message : '创建失败，请重试');
      }
      return null;
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="pa-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="pa-modal pa-agents-create-modal"
        data-testid="pa.agents.create-modal"
        role="dialog"
        aria-modal="true"
        aria-label="新建智能体"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="pa-modal-head">
          <h3 className="pa-modal-title">新建智能体草稿</h3>
          <button type="button" className="wf-btn pa-btn-small" aria-label="关闭新建窗口" onClick={onClose}>关闭</button>
        </div>
        <div className="pa-modal-body">
          <AgentForm
            mode="create"
            initialSpec={EMPTY_SPEC}
            busy={busy}
            onSave={handleSave}
            onCancel={onClose}
            externalError={errorText}
            externalIssues={issues}
          />
        </div>
      </div>
    </div>
  );
}

export function AgentListPage({ onOpenAgent, authFetch, permissions, visible = true }: AgentListPageProps) {
  const [agents, setAgents] = useState<AgentSummary[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [keyword, setKeyword] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');
  const [domainFilter, setDomainFilter] = useState('all');
  const [showCreate, setShowCreate] = useState(false);
  const canEdit = permissions.includes('edit');

  const load = useCallback(async (initial: boolean) => {
    if (initial) setLoading(true);
    try {
      const res = await listAgents(DEFAULT_API_BASE, authFetch);
      setAgents(res.agents);
      setErrorText(null);
    } catch (err) {
      setErrorText(err instanceof Error ? err.message : '加载智能体列表失败');
    } finally {
      setLoading(false);
    }
  }, [authFetch]);

  useEffect(() => {
    if (visible) {
      void load(agents === null);
    }
    // Only reload when list visibility toggles back on.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible, load]);

  const domains = useMemo(() => {
    const set = new Set<string>();
    for (const item of agents ?? []) {
      if (item.domain) set.add(item.domain);
    }
    return Array.from(set).sort();
  }, [agents]);

  const filtered = useMemo(
    () => (agents ?? []).filter((item) => matchesFilter(item, keyword, statusFilter, domainFilter)),
    [agents, keyword, statusFilter, domainFilter],
  );

  const handleCreated = async (saved: AgentDraft) => {
    setShowCreate(false);
    await load(false);
    onOpenAgent(saved.agent_id);
  };

  const isUnfiltered = !keyword.trim() && statusFilter === 'all' && domainFilter === 'all';

  return (
    <div className="pa-agents-page" data-testid="pa.view.agents">
      <header className="pa-page-head">
        <div>
          <h2 className="pa-page-title">智能体管理</h2>
          <p className="pa-page-subtitle">创建、编辑并跟踪智能体草稿与发布状态；草稿配置实时保存到平台存储。</p>
        </div>
        <button
          type="button"
          className="wf-btn wf-btn-primary"
          data-testid="pa.agents.create"
          disabled={!canEdit}
          title={canEdit ? '新建智能体草稿' : '当前身份无编辑权限（edit），无法新建智能体'}
          onClick={() => setShowCreate(true)}
        >
          新建智能体
        </button>
      </header>

      <div className="pa-filter-bar">
        <input
          type="search"
          className="pa-input pa-search-input"
          data-testid="pa.agents.search"
          placeholder="搜索名称、ID 或模型…"
          value={keyword}
          onChange={(event) => setKeyword(event.target.value)}
        />
        <select
          className="pa-input"
          data-testid="pa.agents.filter-status"
          value={statusFilter}
          aria-label="按状态筛选"
          onChange={(event) => setStatusFilter(event.target.value)}
        >
          <option value="all">全部状态</option>
          <option value="draft">草稿</option>
          <option value="staging">灰度</option>
          <option value="production">生产</option>
          <option value="offline">已下线</option>
        </select>
        <select
          className="pa-input"
          data-testid="pa.agents.filter-domain"
          value={domainFilter}
          aria-label="按业务域筛选"
          onChange={(event) => setDomainFilter(event.target.value)}
        >
          <option value="all">全部业务域</option>
          {domains.map((d) => (
            <option key={d} value={d}>{d}</option>
          ))}
        </select>
      </div>

      {errorText ? (
        <div className="pa-error-banner" role="alert" data-testid="pa.agents.error">
          <span>{errorText}</span>
          <button type="button" className="wf-btn pa-btn-small" data-testid="pa.agents.retry" onClick={() => void load(true)}>
            重试
          </button>
        </div>
      ) : null}

      {loading && agents === null ? (
        <div className="pa-empty-card" data-testid="pa.agents.loading">正在加载智能体列表…</div>
      ) : null}

      {!loading || agents !== null ? (
        filtered.length === 0 && !errorText ? (
          <div className="pa-empty-card" data-testid="pa.agents.empty">
            {isUnfiltered ? (
              <>
                <p>{canEdit ? '还没有智能体，点击右上角新建你的第一个智能体' : '还没有智能体，请联系管理员创建或切换为具备编辑权限的身份'}</p>
                {canEdit ? (
                  <button type="button" className="wf-btn wf-btn-primary" onClick={() => setShowCreate(true)}>
                    立即新建智能体
                  </button>
                ) : null}
              </>
            ) : (
              <p>没有符合当前筛选条件的智能体，可调整搜索关键词或筛选条件。</p>
            )}
          </div>
        ) : (
          <div className="pa-card-grid">
            {filtered.map((item) => {
              const risk = item.risk_level === 'high' || item.risk_level === 'medium' ? item.risk_level : 'low';
              return (
                <article
                  key={item.agent_id}
                  className={`pa-agent-card pa-card-accent-${risk}`}
                  data-testid="pa.agents.card"
                  data-agent-id={item.agent_id}
                  onClick={() => onOpenAgent(item.agent_id)}
                >
                  <div className="pa-agent-card-top">
                    <button
                      type="button"
                      className="pa-agent-card-title"
                      data-testid={`pa.agents.open.${item.agent_id}`}
                      onClick={(event) => {
                        event.stopPropagation();
                        onOpenAgent(item.agent_id);
                      }}
                    >
                      {item.title}
                    </button>
                    <RiskBadge level={item.risk_level} />
                  </div>
                  <div className="pa-agent-card-id pa-mono">{item.agent_id}</div>
                  <div className="pa-agent-card-row">
                    <AgentStatusBadges
                      status={item.status}
                      latestVersion={item.latest_version}
                      draftRevision={item.draft_revision}
                    />
                    <span className="pa-domain-tag">{item.domain || '未分业务域'}</span>
                  </div>
                  <div className="pa-agent-card-meta">模型：{item.model || '未设置'}</div>
                  <div className="pa-agent-card-meta">负责人：{ownerText(item)}</div>
                  <div className="pa-agent-card-meta">
                    工具 {item.tool_count ?? 0} · 技能 {item.skill_count ?? 0} · 成员 {item.subagent_count ?? 0}
                  </div>
                </article>
              );
            })}
          </div>
        )
      ) : null}

      {showCreate ? (
        <CreateAgentDialog authFetch={authFetch} onClose={() => setShowCreate(false)} onCreated={handleCreated} />
      ) : null}
    </div>
  );
}
