import { useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { DynamicWorkflowsPanel } from '../../dynamic-workflows';
import type { IdentitySelection } from '../../identity';
import { WorkflowDesignerPanel } from '../../workflow-designer/workflow-designer-panel';
import { DelegationPage } from './delegation/delegation-page';

type SubTab = 'delegation' | 'flow' | 'dynamic';

export interface OrchestrationPageProps {
  subTab?: string;
  demoPresets: boolean;
  identity: IdentitySelection;
  authFetch: typeof fetch;
  permissions: string[];
  onNavigate: (target: string) => void;
}

const SUBTABS: Array<{ key: SubTab; label: string; testId: string }> = [
  { key: 'delegation', label: '委派编排', testId: 'pa.orchestration.tab.delegation' },
  { key: 'flow', label: '流程编排', testId: 'pa.orchestration.tab.flow' },
  { key: 'dynamic', label: '动态脚本编排', testId: 'pa.orchestration.tab.dynamic' },
];

export function OrchestrationPage({ subTab, demoPresets, identity, authFetch, permissions, onNavigate }: OrchestrationPageProps) {
  const activeSub: SubTab = subTab === 'flow' || subTab === 'dynamic' ? subTab : 'delegation';
  const [visited, setVisited] = useState<SubTab[]>([activeSub]);

  useEffect(() => {
    setVisited((prev) => (prev.includes(activeSub) ? prev : [...prev, activeSub]));
  }, [activeSub]);

  return (
    <div className="pa-orchestration-page" data-testid="pa.view.orchestration">
      <div className="pa-subtabs" role="tablist" aria-label="编排方式切换">
        {SUBTABS.map((tab) => (
          <button
            key={tab.key}
            type="button"
            role="tab"
            aria-selected={activeSub === tab.key}
            className={`pa-tab-btn${activeSub === tab.key ? ' pa-tab-btn-active' : ''}`}
            data-testid={tab.testId}
            onClick={() => onNavigate(`/orchestration/${tab.key}`)}
          >
            {tab.label}
          </button>
        ))}
      </div>
      <div className="pa-orchestration-body">
        {visited.includes('delegation') ? (
          <div className="pa-keepalive-pane" data-pa-subpane="delegation" hidden={activeSub !== 'delegation'}>
            <DelegationPage identity={identity} authFetch={authFetch} permissions={permissions} onNavigate={onNavigate} />
          </div>
        ) : null}
        {visited.includes('flow') ? (
          <div className="pa-keepalive-pane" data-pa-subpane="flow" hidden={activeSub !== 'flow'}>
            <WorkflowDesignerPanel
              initialDemoPresets={demoPresets}
              demoPresets={demoPresets}
              identity={identity}
              authFetch={authFetch}
              permissions={permissions}
              onOpenApprovalCenter={() => onNavigate('/governance')}
            />
          </div>
        ) : null}
        {visited.includes('dynamic') ? (
          <div className="pa-keepalive-pane" data-pa-subpane="dynamic" hidden={activeSub !== 'dynamic'}>
            <DynamicWorkflowsPanel
              apiBase={DEFAULT_API_BASE}
              headers={identity.headers}
              onOpenApprovalCenter={() => onNavigate('/governance')}
            />
          </div>
        ) : null}
      </div>
    </div>
  );
}
