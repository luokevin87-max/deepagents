import type { ValidationIssue } from './types/workflow-ir';

interface ValidationReportModalProps {
  valid: boolean;
  summary: string;
  issues: ValidationIssue[];
  onClose: () => void;
  onLocate: (issue: ValidationIssue) => void;
}

/** 检查流程校验报告弹窗：显示 `valid` 与逐条中文错误，点击条目定位画布节点。 */
export function ValidationReportModal({
  valid,
  summary,
  issues,
  onClose,
  onLocate,
}: ValidationReportModalProps) {
  return (
    <div className="wf-modal-backdrop" data-testid="wf.validate.modal-backdrop" role="presentation">
      <div className="wf-modal" role="dialog" aria-label="流程检查报告" data-testid="wf.validate.modal">
        <div className="wf-modal-header">
          <strong>流程检查报告</strong>
          <button type="button" className="wf-btn wf-btn-small" data-testid="wf.validate.modal.close" onClick={onClose}>
            关闭
          </button>
        </div>
        <div className="wf-modal-body">
          <div
            className={`wf-validation-modal-status ${valid ? 'wf-validation-ok' : 'wf-validation-bad'}`}
            data-testid="wf.validate.modal.summary"
            data-valid={valid ? 'true' : 'false'}
          >
            {valid ? 'valid：是（流程校验通过）' : `valid：否（发现 ${issues.length} 个问题）`} · {summary}
          </div>
          <div className="wf-validation-modal-list">
            {issues.length === 0 ? (
              <div className="wf-modal-empty" data-testid="wf.validate.modal.empty">
                未发现问题，可以发布上线或进行试运行。
              </div>
            ) : (
              issues.map((issue, index) => (
                <button
                  key={`${issue.code}-${index}`}
                  type="button"
                  className="wf-validation-item"
                  data-testid={`wf.validate.modal.issue.${index}`}
                  data-node-id={issue.node_id ?? ''}
                  onClick={() => {
                    onLocate(issue);
                    onClose();
                  }}
                >
                  <div className="wf-validation-msg">
                    [{issue.severity === 'warning' ? '警告' : '错误'}] {issue.node_id ? `节点 ${issue.node_id}：` : ''}
                    {issue.message_zh}
                  </div>
                  {issue.field_path ? <div className="wf-validation-field">字段位置：{issue.field_path}</div> : null}
                  {issue.suggestion_zh ? <div className="wf-validation-suggestion">{issue.suggestion_zh}</div> : null}
                </button>
              ))
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

interface PublishConfirmModalProps {
  revision: number | null;
  sha256: string;
  changeNote: string;
  errorMessage: string | null;
  conflict: boolean;
  busy: boolean;
  onChangeNote: (value: string) => void;
  onConfirm: () => void;
  onCancel: () => void;
  onReloadLatest: () => void;
}

/** 发布上线确认弹窗：与试运行明确区分，展示 revision、逻辑摘要、change_note 与不可变提示。 */
export function PublishConfirmModal({
  revision,
  sha256,
  changeNote,
  errorMessage,
  conflict,
  busy,
  onChangeNote,
  onConfirm,
  onCancel,
  onReloadLatest,
}: PublishConfirmModalProps) {
  return (
    <div className="wf-modal-backdrop" data-testid="wf.publish.modal-backdrop" role="presentation">
      <div className="wf-modal" role="dialog" aria-label="发布上线确认" data-testid="wf.publish.modal">
        <div className="wf-modal-header">
          <strong>发布上线（生成不可变正式版本）</strong>
          <button type="button" className="wf-btn wf-btn-small" data-testid="wf.publish.cancel" onClick={onCancel}>
            取消
          </button>
        </div>
        <div className="wf-modal-body">
          <div className="wf-publish-meta" data-testid="wf.publish.revision">
            当前草稿 revision：{revision !== null ? revision : '尚未保存到服务端'}
          </div>
          <div className="wf-publish-meta" data-testid="wf.publish.sha">
            逻辑摘要 ir_sha256：<code>{sha256}</code>
          </div>
          <div className="wf-publish-tip" data-testid="wf.publish.tip">
            发布后将生成不可变版本，后续修改草稿不影响该版本；试运行跑草稿快照，不代表已上线。发布会基于服务端已保存草稿执行。
          </div>
          <label className="wf-field">
            <span>发布说明（change_note）</span>
            <textarea
              aria-label="发布说明"
              data-testid="wf.publish.note-input"
              value={changeNote}
              rows={3}
              placeholder="例如：调整大额事项审批分支"
              onChange={(event) => onChangeNote(event.target.value)}
            />
          </label>
          {errorMessage ? (
            <div className="wf-publish-error" role="alert" data-testid="wf.publish.error">
              {errorMessage}
            </div>
          ) : null}
          {conflict ? (
            <div className="wf-draft-conflict" data-testid="wf.publish.conflict">
              远端草稿已变化，为避免覆盖他人修改，请先加载最新草稿合并。
              <button type="button" className="wf-btn wf-btn-small" data-testid="wf.publish.reload-latest" onClick={onReloadLatest}>
                加载最新草稿
              </button>
            </div>
          ) : null}
        </div>
        <div className="wf-modal-footer">
          <button
            type="button"
            className="wf-btn wf-btn-publish"
            data-testid="wf.publish.confirm"
            disabled={busy}
            onClick={onConfirm}
          >
            {busy ? '发布中…' : '确认发布上线'}
          </button>
        </div>
      </div>
    </div>
  );
}
