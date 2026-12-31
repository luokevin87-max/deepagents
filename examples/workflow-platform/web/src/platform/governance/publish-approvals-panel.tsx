import { useCallback, useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError } from '../api-client';
import type { PublishApprovalItem } from '../agents/api-publish';
import { decidePublishApproval, listPublishApprovals } from '../agents/api-publish';
import '../../styles/platform-publish.css';

export interface PublishApprovalsPanelProps {
  agentId: string;
  permissions: string[];
  authFetch: typeof fetch;
  apiBase?: string;
  onChanged?: () => void | Promise<void>;
}

function newRequestId(): string {
  const uuidFn = globalThis.crypto?.randomUUID;
  if (typeof uuidFn === 'function') {
    return `ui_${uuidFn.call(globalThis.crypto)}`;
  }
  return `ui_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

function statusLabel(status: string): string {
  const map: Record<string, string> = {
    pending: '待审批',
    approved: '已通过',
    rejected: '已驳回',
    approving: '处理中',
  };
  return map[status] ?? status;
}

export function PublishApprovalsPanel({ agentId, permissions, authFetch, apiBase = DEFAULT_API_BASE, onChanged }: PublishApprovalsPanelProps) {
  const [statusFilter, setStatusFilter] = useState<'pending' | 'all'>('pending');
  const [items, setItems] = useState<PublishApprovalItem[]>([]);
  const [comments, setComments] = useState<Record<string, string>>({});
  const [busyId, setBusyId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const canPublish = permissions.includes('publish');

  const load = useCallback(async () => {
    try {
      const rows = await listPublishApprovals({ agent_id: agentId, status: statusFilter }, apiBase, authFetch);
      setItems(rows);
    } catch (err) {
      setErrorMsg(err instanceof PlatformApiError ? err.messageZh : '加载发布审批列表失败');
    }
  }, [agentId, apiBase, authFetch, statusFilter]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleDecision = async (item: PublishApprovalItem, decision: 'approve' | 'reject') => {
    const comment = comments[item.publish_approval_id] ?? '';
    setNotice(null);
    setErrorMsg(null);
    if (decision === 'reject' && !comment.trim()) {
      setErrorMsg('驳回发布申请时请填写驳回意见');
      return;
    }
    setBusyId(item.publish_approval_id);
    try {
      const res = await decidePublishApproval(
        item.publish_approval_id,
        { decision, request_id: newRequestId(), comment },
        apiBase,
        authFetch,
      );
      if (res.published || res.status === 'approved') {
        setNotice(`批准成功，版本已生效（v${res.version ?? '-'}）`);
      } else {
        setNotice('已驳回该发布申请并记录审批结果');
      }
      await load();
      await onChanged?.();
    } catch (err) {
      setErrorMsg(err instanceof PlatformApiError ? err.messageZh : err instanceof Error ? err.message : '审批操作失败');
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="pa-pub-approvals-panel" data-testid="pa.publish-approvals.panel">
      <div className="pa-pub-approvals-head">
        <h4>发布审批区</h4>
        <div className="pa-pub-approvals-tools">
          <label>
            状态筛选
            <select
              data-testid="pa.publish-approvals.status-filter"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value === 'all' ? 'all' : 'pending')}
            >
              <option value="pending">待审批（pending）</option>
              <option value="all">全部（all）</option>
            </select>
          </label>
          <button type="button" className="wf-btn" onClick={() => { window.location.hash = '#/governance'; }}>
            前往治理中心
          </button>
        </div>
      </div>

      {notice ? <div className="pa-pub-success-banner" role="status" data-testid="pa.publish-approvals.notice">{notice}</div> : null}
      {errorMsg ? <div className="pa-pub-error" role="alert" data-testid="pa.publish-approvals.error">{errorMsg}</div> : null}
      {!canPublish ? <div className="pa-pub-perm-hint">当前账号无发布权限（需要 publish 权限），仅可查看待办。</div> : null}

      {items.length === 0 ? <div className="pa-pub-empty">当前筛选条件下暂无发布审批待办</div> : null}
      <ul className="pa-pub-approval-list">
        {items.map((item) => (
          <li key={item.publish_approval_id} className="pa-pub-approval-item" data-testid={`pa.publish-approvals.item.${item.publish_approval_id}`}>
            <div className="pa-pub-approval-meta">
              <strong className="pa-pub-mono">{item.publish_approval_id}</strong>
              <span className={`pa-pub-status pa-pub-status-${item.status}`}>{statusLabel(item.status)}</span>
              <span>目标环境：{item.target_status}</span>
              <span>申请人：{item.requested_by || '-'}</span>
            </div>
            <div className="pa-pub-approval-note">变更说明：{item.change_note || '无'}</div>
            {item.status === 'pending' ? (
              <div className="pa-pub-approval-actions">
                <input
                  type="text"
                  placeholder="审批意见（驳回时必填）"
                  data-testid={`pa.publish-approvals.comment.${item.publish_approval_id}`}
                  value={comments[item.publish_approval_id] ?? ''}
                  onChange={(e) => setComments((prev) => ({ ...prev, [item.publish_approval_id]: e.target.value }))}
                />
                <button
                  type="button"
                  className="wf-btn wf-btn-primary"
                  data-testid={`pa.publish-approvals.approve.${item.publish_approval_id}`}
                  disabled={!canPublish || busyId !== null}
                  title={canPublish ? '批准发布' : '无发布权限 (需要 publish 权限)'}
                  onClick={() => void handleDecision(item, 'approve')}
                >
                  批准发布
                </button>
                <button
                  type="button"
                  className="wf-btn"
                  data-testid={`pa.publish-approvals.reject.${item.publish_approval_id}`}
                  disabled={!canPublish || busyId !== null}
                  title={canPublish ? '驳回' : '无发布权限 (需要 publish 权限)'}
                  onClick={() => void handleDecision(item, 'reject')}
                >
                  驳回
                </button>
              </div>
            ) : (
              <div className="pa-pub-approval-note">
                处理结果：{statusLabel(item.status)}{item.version ? ` · 生效版本 v${item.version}` : ''} · 处理人 {item.resolved_by || '-'}
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
