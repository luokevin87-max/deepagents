import type { SceneEntry } from './api-memory';
import { asText, historyText, receiptRefs, statusMeta } from './memory-utils';

export type SceneEntryAction = 'revise' | 'suspect';

export interface SceneEntryCardProps {
  entry: SceneEntry;
  canEdit: boolean;
  busy?: boolean;
  onAction: (action: SceneEntryAction, entry: SceneEntry) => void;
}

export function SceneEntryCard({ entry, canEdit, busy = false, onAction }: SceneEntryCardProps) {
  const meta = statusMeta(entry.status);
  const history = Array.isArray(entry.revision_history) ? entry.revision_history : [];
  const receipts = receiptRefs(Array.isArray(entry.runs) ? entry.runs : []);
  const disabled = !canEdit || busy;
  const disabledTitle = !canEdit ? '无编辑权限' : undefined;

  return (
    <article className="pa-mem-entry-card" data-testid={`pa.mem.entry.${entry.memory_id}`}>
      <div className="pa-mem-entry-head">
        <span className={`pa-mem-status ${meta.className}`} data-testid={`pa.mem.status.${entry.memory_id}`}>
          {meta.label}
        </span>
        <code className="pa-mem-entry-id">{entry.memory_id}</code>
      </div>

      <div className="pa-mem-entry-content">{asText(entry.content)}</div>

      <div className="pa-mem-receipts">
        <span className="pa-mem-receipts-label">来源运行引用：</span>
        {receipts.length > 0 ? (
          <ul className="pa-mem-receipt-list">
            {receipts.map((rid, idx) => (
              <li key={`${rid}-${idx}`} className="pa-mem-chip">{rid}</li>
            ))}
          </ul>
        ) : (
          <span className="pa-mem-muted">暂无关联运行回执</span>
        )}
      </div>

      {entry.suspect_reason ? <div className="pa-mem-muted">存疑原因：{asText(entry.suspect_reason)}</div> : null}

      <details className="pa-mem-history">
        <summary>修订历史（{history.length}）</summary>
        {history.length > 0 ? (
          <ul className="pa-mem-history-list">
            {history.map((item, idx) => (
              <li key={`hist-${idx}`}>{historyText(item)}</li>
            ))}
          </ul>
        ) : (
          <p className="pa-mem-muted">尚无人工修订记录</p>
        )}
      </details>

      <div className="pa-mem-entry-actions">
        <button
          type="button"
          className="pa-mem-btn"
          data-testid={`pa.mem.revise.${entry.memory_id}`}
          disabled={disabled}
          title={disabledTitle}
          onClick={() => onAction('revise', entry)}
        >
          修订
        </button>
        <button
          type="button"
          className="pa-mem-btn pa-mem-btn-warn"
          data-testid={`pa.mem.suspect.${entry.memory_id}`}
          disabled={disabled}
          title={disabledTitle}
          onClick={() => onAction('suspect', entry)}
        >
          标为存疑
        </button>
      </div>
    </article>
  );
}
