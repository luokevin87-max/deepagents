import { useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError } from '../api-client';
import type { PublishResponse } from './api-publish';
import { publishAgent } from './api-publish';
import '../../styles/platform-publish.css';

export interface AgentPublishModalProps {
  agentId: string;
  open: boolean;
  currentRevision?: number | null;
  onClose: () => void;
  onPublished?: (res: PublishResponse) => void | Promise<void>;
  authFetch?: typeof fetch;
  apiBase?: string;
}

function hasGates(res: PublishResponse | null): boolean {
  return Boolean(res && Array.isArray(res.gates) && res.gates.length > 0);
}

function shouldOfferStaging(res: PublishResponse | null, targetStatus: string): boolean {
  if (!res || res.published || targetStatus !== 'production') return false;
  if (res.all_passed !== false) return false;
  const gates = Array.isArray(res.gates) ? res.gates : [];
  return gates.some(
    (g) => !g.passed && (g.gate === 'eval' || String(g.fixable_action ?? '').includes('灰度') || g.message_zh.includes('评测')),
  );
}

export function AgentPublishModal({
  agentId,
  open,
  currentRevision,
  onClose,
  onPublished,
  authFetch,
  apiBase = DEFAULT_API_BASE,
}: AgentPublishModalProps) {
  const [targetStatus, setTargetStatus] = useState<'staging' | 'production'>('staging');
  const [changeNote, setChangeNote] = useState('');
  const [approverComment, setApproverComment] = useState('');
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<PublishResponse | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    if (open) {
      setTargetStatus('staging');
      setChangeNote('');
      setApproverComment('');
      setResult(null);
      setErrorMsg(null);
    }
  }, [open]);

  if (!open) return null;

  const submit = async (overrideTarget?: 'staging' | 'production') => {
    const target = overrideTarget ?? targetStatus;
    setBusy(true);
    setErrorMsg(null);
    try {
      const payload: { target_status: 'staging' | 'production'; change_note: string; approver_comment: string; expected_revision?: number } = {
        target_status: target,
        change_note: changeNote,
        approver_comment: approverComment,
      };
      if (currentRevision !== undefined && currentRevision !== null) {
        payload.expected_revision = currentRevision;
      }
      const res = await publishAgent(agentId, payload, apiBase, authFetch);
      setResult(res);
      if (res.published || res.pending_approval) {
        await onPublished?.(res);
      }
    } catch (err) {
      if (err instanceof PlatformApiError && err.status === 422) {
        const body = (err.payload && typeof err.payload === 'object' ? err.payload : {}) as Record<string, unknown>;
        const detail = (body.detail && typeof body.detail === 'object' ? body.detail : {}) as Record<string, unknown>;
        const gates = Array.isArray(detail.gates) ? detail.gates : (Array.isArray(body.gates) ? body.gates : []);
        if (gates.length > 0) {
          const t = detail.target_status === 'production' ? 'production' : 'staging';
          setResult({
            published: false,
            all_passed: false,
            agent_id: agentId,
            target_status: typeof detail.target_status === 'string' ? detail.target_status : t,
            gates: gates as PublishResponse['gates'],
          });
        } else {
          setErrorMsg(err.messageZh || '发布参数校验失败');
          setResult(null);
        }
      } else if (err instanceof PlatformApiError) {
        setErrorMsg(err.messageZh || '发布提交失败');
        setResult(null);
      } else {
        setErrorMsg(err instanceof Error ? err.message : '发布提交失败，请稍后重试');
        setResult(null);
      }
    } finally {
      setBusy(false);
    }
  };

  const handleToStaging = () => {
    setTargetStatus('staging');
    void submit('staging');
  };

  const showStagingSwitch = shouldOfferStaging(result, targetStatus) || shouldOfferStaging(result, result?.target_status ?? targetStatus);
  const commitSha = result?.yaml_commit_sha || result?.commit_sha || '';

  return (
    <div className="pa-pub-modal-mask" data-testid="pa.publish.modal" role="dialog" aria-modal="true" aria-label="提交上线">
      <div className="pa-pub-modal-card">
        <div className="pa-pub-modal-head">
          <h3>提交上线</h3>
          <span className="pa-pub-mono">{agentId}</span>
        </div>

        <label className="pa-pub-field">
          <span>目标环境</span>
          <select
            data-testid="pa.publish.target-status"
            value={targetStatus}
            disabled={busy}
            onChange={(e) => {
              const v = e.target.value === 'production' ? 'production' : 'staging';
              setTargetStatus(v);
            }}
          >
            <option value="staging">灰度环境（staging）</option>
            <option value="production">生产环境（production）</option>
          </select>
        </label>

        <label className="pa-pub-field">
          <span>变更说明</span>
          <textarea
            data-testid="pa.publish.change-note"
            rows={2}
            placeholder="填写本次上线的变更说明"
            value={changeNote}
            onChange={(e) => setChangeNote(e.target.value)}
          />
        </label>

        <label className="pa-pub-field">
          <span>审批意见</span>
          <textarea
            data-testid="pa.publish.approver-comment"
            rows={2}
            placeholder="直接发布需填写审批意见；走审批待办时可填写申请说明"
            value={approverComment}
            onChange={(e) => setApproverComment(e.target.value)}
          />
        </label>

        <div className="pa-pub-modal-actions">
          <button type="button" className="wf-btn wf-btn-primary" data-testid="pa.publish.submit" disabled={busy} onClick={() => void submit()}>
            {busy ? '提交中…' : '提交上线'}
          </button>
          <button type="button" className="wf-btn" data-testid="pa.publish.close" disabled={busy} onClick={onClose}>
            {result?.published ? '完成' : '取消'}
          </button>
        </div>

        {errorMsg ? (
          <div className="pa-pub-error" role="alert" data-testid="pa.publish.error">
            {errorMsg}
          </div>
        ) : null}

        {hasGates(result) ? (
          <div className="pa-pub-gates" data-testid="pa.publish.gates">
            <div className="pa-pub-gates-title">六道上线闸门核验结果</div>
            {(result?.gates ?? []).map((g) => (
              <div
                key={g.gate}
                className={`pa-pub-gate-item${g.passed ? ' is-pass' : ' is-fail'}`}
                data-testid={`pa.publish.gate.${g.gate}`}
              >
                <span className={`pa-pub-gate-tag${g.passed ? ' is-pass' : ' is-fail'}`}>{g.passed ? '通过' : '未通过'}</span>
                <strong>{g.name_zh}</strong>
                <p>{g.message_zh}</p>
              </div>
            ))}
          </div>
        ) : null}

        {showStagingSwitch ? (
          <button type="button" className="wf-btn pa-pub-staging-btn" data-testid="pa.publish.to-staging" disabled={busy} onClick={handleToStaging}>
            改发灰度环境
          </button>
        ) : null}

        {result && !result.published && result.pending_approval ? (
          <div className="pa-pub-pending-banner" role="status" data-testid="pa.publish.pending">
            已生成发布审批待办（编号 {result.publish_approval_id}），可在下方「版本记录」发布审批区批准后生效。
          </div>
        ) : null}

        {result?.published ? (
          <div className="pa-pub-success-banner" role="status" data-testid="pa.publish.success">
            已发布 v{result.version ?? result.version_number}
            {commitSha ? `，Git 提交 ${commitSha.slice(0, 12)}` : '（未启用 Git 载体）'}
          </div>
        ) : null}
      </div>
    </div>
  );
}
