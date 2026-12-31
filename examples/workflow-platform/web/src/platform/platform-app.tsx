import '../styles.css';
import '../styles/platform-shell.css';
import '../styles/platform-forms.css';
import '../styles/platform-chat.css';
import '../styles/platform-memory.css';
import '../styles/platform-gateway.css';
import { useEffect, useState } from 'react';
import { IDENTITY_PRESETS, registerSharedIdentityHeaders } from '../identity';
import { useIdentityState } from '../workflow-designer/use-identity-state';
import { AgentDetailPage } from './agents/agent-detail-page';
import { AgentListPage } from './agents/agent-list-page';
import { ChatWorkbenchPage } from './chat/chat-workbench-page';
import { GovernancePage } from './governance/governance-page';
import { MemoryCenterPage } from './memory/memory-center-page';
import { OrchestrationPage } from './orchestration/orchestration-page';
import { ModelGatewayPage } from './settings/model-gateway-page';
import { ToolsSkillsPage } from './tools-skills/tools-skills-page';
import { resolveSearchDemoPresets, useHashRoute } from './use-hash-route';
import type { RouteName } from './use-hash-route';

export interface PlatformAppProps {
  initialDemoPresets?: boolean;
}

type TopKey = 'agents' | 'chat' | 'orchestration' | 'tools-skills' | 'memory' | 'governance' | 'model-gateway';

const NAV_ITEMS: Array<{ key: TopKey; label: string; testId: string; path: string }> = [
  { key: 'agents', label: '智能体管理', testId: 'pa.nav.agents', path: '/agents' },
  { key: 'chat', label: '对话工作台', testId: 'pa.nav.chat', path: '/chat' },
  { key: 'orchestration', label: '多智能体编排', testId: 'pa.nav.orchestration', path: '/orchestration' },
  { key: 'tools-skills', label: '工具与技能中心', testId: 'pa.nav.tools-skills', path: '/tools-skills' },
  { key: 'memory', label: '记忆中心', testId: 'pa.nav.memory', path: '/memory' },
  { key: 'governance', label: '治理与运行中心', testId: 'pa.nav.governance', path: '/governance' },
  { key: 'model-gateway', label: '模型网关', testId: 'pa.nav.model-gateway', path: '/model-gateway' },
];

function topKeyOf(routeName: RouteName): TopKey {
  return routeName === 'agent-detail' ? 'agents' : routeName;
}

function encodePathId(id: string): string {
  return encodeURIComponent(id);
}

export function PlatformApp({ initialDemoPresets }: PlatformAppProps = {}) {
  const { route, navigate } = useHashRoute();
  const {
    presetId, setPresetId, customUserId, setCustomUserId, customRolesText, setCustomRolesText,
    identity, authFetch, meInfo, permissions,
  } = useIdentityState();
  const [demoPresets, setDemoPresets] = useState<boolean>(() =>
    resolveSearchDemoPresets(window.location.search, initialDemoPresets),
  );
  const topKey = topKeyOf(route.name);
  const [visited, setVisited] = useState<TopKey[]>(() => [topKey]);

  useEffect(() => {
    setVisited((prev) => (prev.includes(topKey) ? prev : [...prev, topKey]));
  }, [topKey]);

  useEffect(() => {
    registerSharedIdentityHeaders(identity.headers);
    return () => registerSharedIdentityHeaders(null);
  }, [identity.headers]);

  return (
    <div className="pa-shell">
      <aside className="pa-sidebar">
        <div className="pa-brand-wrap">
          <div className="pa-brand">DeepAgents 智能体平台</div>
          <div className="pa-brand-sub">构建 · 编排 · 治理一体化工作台</div>
        </div>
        <nav className="pa-nav" aria-label="平台主导航">
          {NAV_ITEMS.map((item) => {
            const active = topKey === item.key;
            return (
              <button
                key={item.key}
                type="button"
                className={`pa-nav-item${active ? ' pa-nav-item-active' : ''}`}
                data-testid={item.testId}
                aria-current={active ? 'page' : undefined}
                onClick={() => navigate(item.path)}
              >
                {item.label}
              </button>
            );
          })}
        </nav>
        <div className="pa-sidebar-footer">
          <label className="pa-demo-switch" title="开启后显示全部内置演示模板、助手与工具">
            <input
              type="checkbox"
              data-testid="wf.demo-presets.toggle"
              checked={demoPresets}
              onChange={(event) => setDemoPresets(event.target.checked)}
            />
            <span>内置演示样例</span>
          </label>
          <label className="pa-identity-select-wrap">
            <span>当前身份</span>
            <select
              data-testid="wf.identity.preset"
              aria-label="切换当前身份"
              value={presetId}
              onChange={(event) => setPresetId(event.target.value)}
            >
              {IDENTITY_PRESETS.map((option) => (
                <option key={option.id} value={option.id}>{option.label}</option>
              ))}
            </select>
          </label>
          {presetId === 'custom' ? (
            <>
              <input
                className="pa-input pa-identity-input"
                aria-label="自定义用户 ID"
                placeholder="用户 ID（X-User-Id）"
                data-testid="wf.identity.user-id"
                value={customUserId}
                onChange={(event) => setCustomUserId(event.target.value)}
              />
              <input
                className="pa-input pa-identity-input"
                aria-label="自定义角色列表"
                placeholder="角色（逗号分隔，如 finance_lead）"
                data-testid="wf.identity.roles"
                value={customRolesText}
                onChange={(event) => setCustomRolesText(event.target.value)}
              />
            </>
          ) : null}
          <div
            className="pa-identity-current"
            data-testid="wf.identity.current"
            title={`角色: ${(meInfo?.roles ?? identity.roles).join(', ') || '本地默认'} · 权限: ${permissions.join(', ') || '无'}`}
          >
            {meInfo?.user_id ?? identity.userId} · 权限 {permissions.length} 项
          </div>
        </div>
      </aside>

      <main className="pa-content">
        {visited.includes('agents') ? (
          <div className="pa-keepalive-pane" data-pa-pane="agents" hidden={topKey !== 'agents'}>
            <div className="pa-keepalive-pane" hidden={route.name !== 'agents'}>
              <AgentListPage
                visible={route.name === 'agents'}
                authFetch={authFetch}
                permissions={permissions}
                onOpenAgent={(id) => navigate(`/agents/${encodePathId(id)}`)}
              />
            </div>
            <div className="pa-keepalive-pane" hidden={route.name !== 'agent-detail'}>
              {route.name === 'agent-detail' && route.agentId ? (
                <AgentDetailPage
                  agentId={route.agentId}
                  authFetch={authFetch}
                  permissions={permissions}
                  onBack={() => navigate('/agents')}
                  onNavigateChat={(id) => navigate(`/chat/${encodePathId(id)}`)}
                />
              ) : null}
            </div>
          </div>
        ) : null}
        {visited.includes('chat') ? (
          <div className="pa-keepalive-pane" data-pa-pane="chat" hidden={topKey !== 'chat'}>
            <ChatWorkbenchPage
              agentId={route.name === 'chat' ? route.agentId : undefined}
              onNavigate={navigate}
              identity={identity}
              authFetch={authFetch}
              permissions={permissions}
            />
          </div>
        ) : null}
        {visited.includes('orchestration') ? (
          <div className="pa-keepalive-pane" data-pa-pane="orchestration" hidden={topKey !== 'orchestration'}>
            <OrchestrationPage
              subTab={route.name === 'orchestration' ? route.subTab : undefined}
              demoPresets={demoPresets}
              identity={identity}
              authFetch={authFetch}
              permissions={permissions}
              onNavigate={navigate}
            />
          </div>
        ) : null}
        {visited.includes('tools-skills') ? (
          <div className="pa-keepalive-pane" data-pa-pane="tools-skills" hidden={topKey !== 'tools-skills'}>
            <ToolsSkillsPage identity={identity} authFetch={authFetch} permissions={permissions} />
          </div>
        ) : null}
        {visited.includes('memory') ? (
          <div className="pa-keepalive-pane" data-pa-pane="memory" hidden={topKey !== 'memory'}>
            <MemoryCenterPage identity={identity} authFetch={authFetch} permissions={permissions} />
          </div>
        ) : null}
        {visited.includes('governance') ? (
          <div className="pa-keepalive-pane" data-pa-pane="governance" hidden={topKey !== 'governance'}>
            <GovernancePage authFetch={authFetch} permissions={permissions} />
          </div>
        ) : null}
        {visited.includes('model-gateway') ? (
          <div className="pa-keepalive-pane" data-pa-pane="model-gateway" hidden={topKey !== 'model-gateway'}>
            <ModelGatewayPage authFetch={authFetch} />
          </div>
        ) : null}
      </main>
    </div>
  );
}
