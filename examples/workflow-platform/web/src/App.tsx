import { useState } from 'react';
import '@flowgram.ai/free-layout-editor/index.css';
import './styles.css';
import { ApprovalCenter } from './approval-center';
import { DynamicWorkflowsPanel } from './dynamic-workflows';
import { DEFAULT_API_BASE } from './api/workflow-api';
import { IDENTITY_PRESETS } from './identity';
import { WorkflowDesignerPanel } from './workflow-designer/workflow-designer-panel';
import { useIdentityState } from './workflow-designer/use-identity-state';
import { useWorkflowDesignerController } from './workflow-designer/use-workflow-designer-controller';

export interface AppProps {
  /** 开启内置演示样例（包含历史发票演示模板/助手/工具），默认关闭。 */
  initialDemoPresets?: boolean;
}

/** 兼容壳：保留原三标签顶栏与身份切换器，设计器状态托管在顶层控制器以跨标签保留。 */
export function App({ initialDemoPresets }: AppProps = {}) {
  const [activeView, setActiveView] = useState<'designer' | 'approval-center' | 'dynamic'>('designer');
  const {
    presetId, setPresetId, customUserId, setCustomUserId, customRolesText, setCustomRolesText,
    identity, authFetch, meInfo, permissions,
  } = useIdentityState();
  const controller = useWorkflowDesignerController({
    initialDemoPresets,
    identity,
    authFetch,
    permissions,
    activeView,
  });
  const { showDemoPresets, setShowDemoPresets } = controller;

  return (
    <div className="wf-app">
      <div className="wf-topbar">
        <div className="wf-view-tabs" role="tablist" aria-label="工作台视图切换">
          <button
            type="button"
            role="tab"
            aria-selected={activeView === 'designer'}
            className={`wf-view-tab${activeView === 'designer' ? ' wf-view-tab-active' : ''}`}
            data-testid="wf.view-tab.designer"
            onClick={() => setActiveView('designer')}
          >
            流程编排
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeView === 'approval-center'}
            className={`wf-view-tab${activeView === 'approval-center' ? ' wf-view-tab-active' : ''}`}
            data-testid="wf.view-tab.approval-center"
            onClick={() => setActiveView('approval-center')}
          >
            审批中心
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeView === 'dynamic'}
            className={`wf-view-tab${activeView === 'dynamic' ? ' wf-view-tab-active' : ''}`}
            data-testid="wf.view-tab.dynamic"
            onClick={() => setActiveView('dynamic')}
          >
            动态工作流
          </button>
        </div>
        <div className="wf-topbar-right">
          <label className="wf-demo-switch" title="开启后显示全部内置演示模板、助手与工具">
            <input
              type="checkbox"
              data-testid="wf.demo-presets.toggle"
              checked={showDemoPresets}
              onChange={(event) => setShowDemoPresets(event.target.checked)}
            />
            <span>内置演示样例</span>
          </label>
          <div className="wf-identity-bar">
          <label className="wf-input-item">
            当前身份
            <select
              aria-label="切换当前身份"
              data-testid="wf.identity.preset"
              value={presetId}
              onChange={(event) => setPresetId(event.target.value)}
            >
              {IDENTITY_PRESETS.map((option) => (
                <option key={option.id} value={option.id}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          {presetId === 'custom' ? (
            <>
              <input
                className="wf-identity-input"
                aria-label="自定义用户 ID"
                placeholder="用户 ID（X-User-Id）"
                data-testid="wf.identity.user-id"
                value={customUserId}
                onChange={(event) => setCustomUserId(event.target.value)}
              />
              <input
                className="wf-identity-input"
                aria-label="自定义角色列表"
                placeholder="角色（逗号分隔，如 finance_lead）"
                data-testid="wf.identity.roles"
                value={customRolesText}
                onChange={(event) => setCustomRolesText(event.target.value)}
              />
            </>
          ) : null}
          <span
            className="wf-identity-current"
            data-testid="wf.identity.current"
            title={`权限明细: ${permissions.join(', ') || '无'}`}
          >
            {meInfo?.user_id ?? identity.userId} · 角色 {(meInfo?.roles ?? identity.roles).join(', ') || '本地默认'} · 权限 {permissions.length} 项
          </span>
          </div>
        </div>
      </div>
      {activeView === 'approval-center' ? (
        <ApprovalCenter
          apiBase={DEFAULT_API_BASE}
          fetchImpl={authFetch}
          permissions={permissions}
        />
      ) : activeView === 'dynamic' ? (
        <DynamicWorkflowsPanel
          apiBase={DEFAULT_API_BASE}
          headers={identity.headers}
          onOpenApprovalCenter={() => setActiveView('approval-center')}
        />
      ) : (
        <WorkflowDesignerPanel
          controller={controller}
          initialDemoPresets={initialDemoPresets}
          identity={identity}
          authFetch={authFetch}
          permissions={permissions}
          demoPresets={showDemoPresets}
          activeView={activeView}
        />
      )}
    </div>
  );
}
