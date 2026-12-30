import { mapVersionOptions, shortSha256, versionLabelOf } from '../versioning';
import { GENERIC_GUIDE_TEXT, GENERIC_TEMPLATE_KEY } from './designer-constants';
import type { WorkflowDesignerController } from './use-workflow-designer-controller';

export function DesignerToolbar({ c }: { c: WorkflowDesignerController }) {
  const {
    ir, handleTemplateChange, templateOptionList, showDemoPresets, handleSaveDraft, readonly,
    handleLoadDraft, draftRevision, draftStatus, selectedVersion, handleVersionChange, versions,
    refreshVersions, canPublish, handleOpenPublish, versionStatus, trialFields, inputText,
    setInputText, isRunning, canTrialRun, handleTrialRun, canCancelRun, handleCancelRun,
    handleValidate, runStatusText, runModeText, rejectInfo,
  } = c;
  return (
      <div className="wf-toolbar">
        <div className="wf-toolbar-row wf-toolbar-main-row">
          <div className="wf-toolbar-group">
            <span className="wf-toolbar-title">{ir.title}</span>
            <label className="wf-input-item">
              模板
              <select
                aria-label="选择工作流模板"
                data-testid="wf.template.select"
                value={ir.workflow_id}
                onChange={(e) => handleTemplateChange(e.target.value)}
              >
                {!templateOptionList.some((option) => option.value === ir.workflow_id) ? (
                  <option value={ir.workflow_id}>{ir.title}</option>
                ) : null}
                {templateOptionList.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
            {showDemoPresets ? (
              <>
                <button
                  type="button"
                  className="wf-btn"
                  data-testid="wf.approval.template-button"
                  onClick={() => handleTemplateChange('invoice_approval')}
                >
                  加载发票审批模板
                </button>
                <button
                  type="button"
                  className="wf-btn"
                  data-testid="wf.parallel.template-button"
                  onClick={() => handleTemplateChange('invoice_parallel')}
                >
                  加载并行审核模板
                </button>
              </>
            ) : null}
          </div>
          <div className="wf-toolbar-group">
            <button
              type="button"
              className="wf-btn"
              data-testid="wf.draft.save"
              disabled={readonly}
              onClick={() => void handleSaveDraft()}
            >
              保存草稿
            </button>
            <button
              type="button"
              className="wf-btn"
              data-testid="wf.draft.load"
              onClick={() => void handleLoadDraft()}
            >
              加载草稿
            </button>
            <span className="wf-draft-revision" data-testid="wf.draft.revision">
              {draftRevision !== null ? `revision ${draftRevision}` : 'revision 未加载'}
            </span>
            <span className="wf-draft-status" data-testid="wf.draft.status">
              {draftStatus}
            </span>
          </div>
          <div className="wf-toolbar-publish-group">
            <label className="wf-input-item">
              已发布版本
              <select
                aria-label="选择已发布版本"
                data-testid="wf.version.select"
                value={selectedVersion}
                onChange={(event) => handleVersionChange(event.target.value)}
              >
                <option value="">当前草稿 (revision {draftRevision ?? '-'})</option>
                {mapVersionOptions(versions).map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              className="wf-btn wf-btn-small"
              data-testid="wf.version.refresh"
              onClick={() => void refreshVersions(ir.workflow_id)}
            >
              刷新
            </button>
            <button
              type="button"
              className="wf-btn wf-btn-publish"
              data-testid="wf.publish.button"
              disabled={readonly || !canPublish}
              title={!canPublish ? '当前角色无 publish 权限，不可发布上线' : undefined}
              onClick={handleOpenPublish}
            >
              发布上线
            </button>
            {versionStatus ? (
              <span className="wf-version-status" data-testid="wf.version.status">
                {versionStatus}
              </span>
            ) : null}
          </div>
        </div>

        <div className="wf-toolbar-row">
          <div className="wf-toolbar-group wf-trial-group">
            <span className="wf-trial-tag">试运行输入</span>
            {trialFields.map((field) => (
              <label key={field.name} className="wf-input-item">
                {field.title}
                {field.required ? ' *' : ''}
                <input
                  aria-label={`试运行${field.title}`}
                  type={field.type === 'number' || field.type === 'integer' ? 'number' : 'text'}
                  inputMode={field.type === 'number' || field.type === 'integer' ? 'decimal' : undefined}
                  data-testid={`wf.input.${field.name}`}
                  value={inputText[field.name] ?? ''}
                  onChange={(e) => setInputText((prev) => ({ ...prev, [field.name]: e.target.value }))}
                />
              </label>
            ))}
            <button
              type="button"
              className="wf-btn wf-btn-primary"
              data-testid="wf.run.button"
              disabled={isRunning || !canTrialRun}
              title={!canTrialRun ? '当前角色无 run 或 edit 权限，不可试运行' : undefined}
              onClick={() => void handleTrialRun()}
            >
              {isRunning ? '运行中…' : '试运行'}
            </button>
            <button
              type="button"
              className="wf-btn"
              data-testid="wf.cancel.button"
              disabled={!canCancelRun}
              onClick={() => void handleCancelRun()}
            >
              取消运行
            </button>
            <button
              type="button"
              className="wf-btn"
              data-testid="wf.validate.button"
              onClick={() => void handleValidate()}
            >
              检查流程
            </button>
            <span className="wf-run-status" data-testid="wf.run.status">
              {runStatusText}
            </span>
            {runModeText ? (
              <span className="wf-run-mode-badge" data-testid="wf.run.mode-badge">
                {runModeText}
              </span>
            ) : null}
            <span className="wf-reject-reason" data-testid="wf.reject-reason">
              {rejectInfo?.reason ?? ''}
            </span>
          </div>
        </div>
      </div>
  );
}

export function DesignerBanners({ c }: { c: WorkflowDesignerController }) {
  const {
    businessTemplates, ir, draftConflict, draftStatus, handleLoadDraft, previewVersion,
    handleReturnToDraft, publishResult, isRunning, canEdit, canPublish,
  } = c;
  return (
    <>
      {(() => {
        const guideItem = businessTemplates.find(
          (item) => item.key === ir.workflow_id || item.workflow_id === ir.workflow_id,
        );
        const guideText =
          guideItem?.operation_guide_zh ||
          guideItem?.description_zh ||
          (ir.workflow_id === GENERIC_TEMPLATE_KEY ? GENERIC_GUIDE_TEXT : undefined);
        return guideText ? (
          <div className="wf-template-guide" data-testid="wf.template.guide" title={guideText}>
            <span className="wf-template-guide-text">{guideText}</span>
          </div>
        ) : null;
      })()}

      {draftConflict ? (
        <div className="wf-conflict-banner" role="alert" data-testid="wf.draft.conflict">
          <span>{draftStatus || '草稿已被他人修改，请刷新合并后再保存'}</span>
          <button
            type="button"
            className="wf-btn wf-btn-small"
            data-testid="wf.draft.reload-latest"
            onClick={() => void handleLoadDraft()}
          >
            加载最新草稿
          </button>
        </div>
      ) : null}
      {previewVersion ? (
        <div className="wf-preview-banner" data-testid="wf.version.preview-banner">
          <span>
            正在只读预览已发布版本 {versionLabelOf(previewVersion)}（不影响当前草稿；ir_sha256: {shortSha256(previewVersion.ir_sha256)}）
          </span>
          <button
            type="button"
            className="wf-btn wf-btn-small"
            data-testid="wf.version.back-to-draft"
            onClick={handleReturnToDraft}
          >
            返回当前草稿
          </button>
        </div>
      ) : null}
      {publishResult ? (
        <div className="wf-publish-result" data-testid="wf.publish.result">
          发布成功：不可变版本 {versionLabelOf(publishResult)}，ir_sha256: {publishResult.ir_sha256}
        </div>
      ) : null}
      {isRunning ? (
        <div className="wf-readonly-banner" data-testid="wf.readonly.banner">
          试运行进行中：画布已切换为只读，运行结束后可继续编辑
        </div>
      ) : null}
      {!canEdit ? (
        <div className="wf-readonly-banner" data-testid="wf.rbac.readonly-banner">
          当前角色无编辑权限，画布为只读模式
        </div>
      ) : null}
      {canEdit && !canPublish ? (
        <div className="wf-readonly-banner" data-testid="wf.rbac.no-publish-hint">
          当前角色无发布权限（publish），发布按钮已禁用
        </div>
      ) : null}
    </>
  );
}
