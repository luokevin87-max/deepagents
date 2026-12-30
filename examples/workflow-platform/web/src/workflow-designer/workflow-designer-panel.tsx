import { useEffect } from 'react';
import { PublishConfirmModal, ValidationReportModal } from '../workflow-modals';
import type { IdentitySelection } from '../identity';
import { DesignerBody } from './workflow-designer-body';
import { DesignerBanners, DesignerToolbar } from './workflow-designer-toolbar';
import { useWorkflowDesignerController } from './use-workflow-designer-controller';
import type { WorkflowDesignerController } from './use-workflow-designer-controller';
import '@flowgram.ai/free-layout-editor/index.css';
import '../styles.css';

export type { WorkflowDesignerController } from './use-workflow-designer-controller';

/** Frozen props for embedding the workflow designer with or without an external controller. */
export interface WorkflowDesignerPanelProps {
  initialDemoPresets?: boolean;
  demoPresets?: boolean;
  identity?: IdentitySelection;
  authFetch?: typeof fetch;
  permissions?: string[];
  activeView?: string;
  controller?: WorkflowDesignerController;
  onOpenApprovalCenter?: () => void;
}

function WorkflowDesignerPanelView({ controller }: { controller: WorkflowDesignerController }) {
  const {
    ctxRef, canvasKey, validationModalOpen, validationValid, validationSummary, validationIssues,
    setValidationModalOpen, handleIssueLocate, publishModalOpen, draftRevision, publishSha,
    publishNote, setPublishNote, publishError, publishConflict, publishBusy, handleConfirmPublish,
    setPublishModalOpen, handleLoadDraft,
  } = controller;

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const host = document.querySelector<HTMLElement>('.wf-canvas');
      if (!host || host.clientWidth < 200 || host.clientHeight < 200) {
        return;
      }
      void ctxRef.current?.tools.fitView().catch(() => undefined);
    }, 120);
    return () => window.clearTimeout(timer);
  }, [canvasKey, ctxRef]);

  return (
    <div className="wf-designer-view" data-testid="wf.designer.view">
      <DesignerToolbar c={controller} />
      <DesignerBanners c={controller} />
      <DesignerBody c={controller} />
      {validationModalOpen ? (
        <ValidationReportModal
          valid={validationValid}
          summary={validationSummary}
          issues={validationIssues ?? []}
          onClose={() => setValidationModalOpen(false)}
          onLocate={handleIssueLocate}
        />
      ) : null}
      {publishModalOpen ? (
        <PublishConfirmModal
          revision={draftRevision}
          sha256={publishSha}
          changeNote={publishNote}
          errorMessage={publishError}
          conflict={publishConflict}
          busy={publishBusy}
          onChangeNote={setPublishNote}
          onConfirm={() => void handleConfirmPublish()}
          onCancel={() => setPublishModalOpen(false)}
          onReloadLatest={() => {
            setPublishModalOpen(false);
            void handleLoadDraft();
          }}
        />
      ) : null}
    </div>
  );
}

function SelfContainedPanel(props: WorkflowDesignerPanelProps) {
  const controller = useWorkflowDesignerController({
    initialDemoPresets: props.initialDemoPresets,
    identity: props.identity,
    authFetch: props.authFetch,
    permissions: props.permissions,
    demoPresets: props.demoPresets,
    activeView: props.activeView,
  });
  return <WorkflowDesignerPanelView controller={controller} />;
}

/** Standalone embeddable workflow designer without the legacy three-tab topbar. */
export function WorkflowDesignerPanel(props: WorkflowDesignerPanelProps) {
  if (props.controller) {
    return <WorkflowDesignerPanelView controller={props.controller} />;
  }
  return <SelfContainedPanel {...props} />;
}
