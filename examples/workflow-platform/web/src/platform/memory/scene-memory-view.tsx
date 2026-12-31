import { useCallback, useEffect, useState } from 'react';
import { PlatformApiError } from '../api-client';
import {
  consolidateScene,
  fetchSceneMemory,
  fetchSceneRunReplay,
  reviseSceneEntry,
  suspectSceneEntry,
} from './api-memory';
import type { RunReplayData, SceneEntry, SceneMemoryDetail } from './api-memory';
import { asText, recordOf, runIdOf } from './memory-utils';
import { SceneEntryCard } from './scene-entry-card';
import type { SceneEntryAction } from './scene-entry-card';

export interface SceneMemoryViewProps {
  sceneId: string;
  apiBase: string;
  authFetch?: typeof fetch;
  canEdit: boolean;
  refreshToken?: number;
}

interface ModalState {
  kind: SceneEntryAction;
  entry: SceneEntry;
}

function errorMessage(err: unknown, fallback: string): string {
  return err instanceof PlatformApiError && err.messageZh ? err.messageZh : fallback;
}

export function SceneMemoryView({ sceneId, apiBase, authFetch, canEdit, refreshToken = 0 }: SceneMemoryViewProps) {
  const [detail, setDetail] = useState<SceneMemoryDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyConsolidate, setBusyConsolidate] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [modal, setModal] = useState<ModalState | null>(null);
  const [modalContent, setModalContent] = useState('');
  const [modalReason, setModalReason] = useState('');
  const [modalError, setModalError] = useState<string | null>(null);
  const [modalSubmitting, setModalSubmitting] = useState(false);

  const [replay, setReplay] = useState<{
    runId: string;
    loading: boolean;
    data?: RunReplayData;
    error?: string;
  } | null>(null);

  const loadDetail = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await fetchSceneMemory(apiBase, sceneId, authFetch);
      setDetail(data);
    } catch (err) {
      setError(errorMessage(err, '场景记忆加载失败'));
    } finally {
      setLoading(false);
    }
  }, [apiBase, sceneId, authFetch]);

  useEffect(() => {
    void loadDetail();
  }, [loadDetail, refreshToken]);

  const runConsolidate = async (mode: 'light' | 'heavy') => {
    if (!canEdit || busyConsolidate) return;
    setBusyConsolidate(true);
    setError(null);
    setNotice(null);
    try {
      await consolidateScene(apiBase, sceneId, mode, authFetch);
      setNotice(mode === 'light' ? '轻档巩固完成：已收集待巩固素材' : '重档巩固完成：场景手册已更新');
      await loadDetail();
    } catch (err) {
      setError(errorMessage(err, '巩固操作失败'));
    } finally {
      setBusyConsolidate(false);
    }
  };

  const openModal = (kind: SceneEntryAction, entry: SceneEntry) => {
    setModal({ kind, entry });
    setModalContent(asText(entry.content));
    setModalReason('');
    setModalError(null);
  };

  const closeModal = () => {
    if (modalSubmitting) return;
    setModal(null);
    setModalError(null);
  };

  const submitModal = async () => {
    if (!modal || modalSubmitting) return;
    const reason = modalReason.trim();
    const content = modalContent.trim();
    if (!reason) {
      setModalError('请填写操作原因后再确认');
      return;
    }
    if (modal.kind === 'revise' && !content) {
      setModalError('修订内容不能为空');
      return;
    }
    setModalSubmitting(true);
    setModalError(null);
    setError(null);
    try {
      if (modal.kind === 'revise') {
        await reviseSceneEntry(apiBase, sceneId, modal.entry.memory_id, { content, reason }, authFetch);
        setNotice('条目修订成功');
      } else {
        await suspectSceneEntry(apiBase, sceneId, modal.entry.memory_id, { reason }, authFetch);
        setNotice('条目已标为存疑');
      }
      setModal(null);
      await loadDetail();
    } catch (err) {
      const msg = errorMessage(err, '保存失败，请稍后重试');
      setModalError(msg);
      setError(msg);
    } finally {
      setModalSubmitting(false);
    }
  };

  const openReplay = async (runId: string) => {
    setReplay({ runId, loading: true });
    try {
      const data = await fetchSceneRunReplay(apiBase, sceneId, runId, authFetch);
      setReplay({ runId, loading: false, data });
    } catch (err) {
      setReplay({ runId, loading: false, error: errorMessage(err, '无法加载运行回放') });
    }
  };

  const entries = detail?.entries ?? [];
  const runs = detail?.runs ?? [];
  const inbox = detail?.inbox ?? [];
  const inboxStats = detail?.inbox_stats ?? {};
  const injection = detail?.injection ?? {};
  const indexBytes = Number(injection.index_bytes ?? 0) || 0;
  const budgetBytes = Number(injection.budget_bytes ?? 4096) || 4096;
  const pct = Math.min(100, Math.max(0, Math.round((indexBytes / budgetBytes) * 100)));
  const playbookMd = detail?.playbook_markdown ?? '';
  const replayRun = replay ? runs.find((r, idx) => runIdOf(r, idx) === replay.runId) : undefined;

  return (
    <div className="pa-mem-view" data-testid="pa.mem.view.scene">
      <div className="pa-mem-toolbar">
        <div>
          <h3 className="pa-mem-title">场景共享记忆 · {sceneId}</h3>
          <p className="pa-mem-subtitle">团队经验手册、条目三态治理与运行来源追踪</p>
        </div>
        <div className="pa-mem-toolbar-actions">
          <button
            type="button"
            className="pa-mem-btn"
            data-testid="pa.mem.consolidate.light"
            disabled={!canEdit || busyConsolidate}
            title={!canEdit ? '无编辑权限' : undefined}
            onClick={() => void runConsolidate('light')}
          >
            轻档巩固
          </button>
          <button
            type="button"
            className="pa-mem-btn pa-mem-btn-primary"
            data-testid="pa.mem.consolidate.heavy"
            disabled={!canEdit || busyConsolidate}
            title={!canEdit ? '无编辑权限' : undefined}
            onClick={() => void runConsolidate('heavy')}
          >
            重档巩固
          </button>
        </div>
      </div>

      {notice ? <div className="pa-mem-notice" data-testid="pa.mem.notice">{notice}</div> : null}
      {error ? <div className="pa-mem-error" data-testid="pa.mem.error">{error}</div> : null}
      {loading ? <p className="pa-mem-muted">正在加载场景记忆…</p> : null}

      <div className="pa-mem-budget" data-testid="pa.mem.budget">
        <div className="pa-mem-budget-row">
          <span>当前注入索引预算占用</span>
          <span>{indexBytes} / {budgetBytes} bytes（{pct}%）</span>
        </div>
        <div className="pa-mem-progress"><div style={{ width: `${pct}%` }} /></div>
      </div>

      <section className="pa-mem-card" data-testid="pa.mem.playbook">
        <h4 className="pa-mem-card-title">场景手册（Playbook）</h4>
        {playbookMd ? (
          <pre className="pa-mem-pre">{playbookMd}</pre>
        ) : (
          <p className="pa-mem-muted">尚未生成场景手册（可执行巩固生成）</p>
        )}
      </section>

      <section className="pa-mem-section">
        <h4 className="pa-mem-card-title">经验条目（{entries.length}）</h4>
        {entries.length === 0 ? <p className="pa-mem-muted">暂无经验条目</p> : null}
        <div className="pa-mem-entry-list">
          {entries.map((entry) => (
            <SceneEntryCard
              key={entry.memory_id}
              entry={entry}
              canEdit={canEdit}
              busy={busyConsolidate}
              onAction={openModal}
            />
          ))}
        </div>
      </section>

      <section className="pa-mem-card" data-testid="pa.mem.runs">
        <h4 className="pa-mem-card-title">历史运行与结果回执（{runs.length}）</h4>
        {runs.length === 0 ? <p className="pa-mem-muted">暂无运行回执</p> : null}
        <ul className="pa-mem-run-list">
          {runs.map((run, idx) => {
            const runId = runIdOf(run, idx);
            return (
              <li key={`${runId}-${idx}`} className="pa-mem-run-item">
                <div>
                  <strong>{runId}</strong>
                  <span className="pa-mem-run-meta">结果：{asText(run?.outcome, '-')}</span>
                  <span className="pa-mem-run-meta">时间：{asText(run?.finished_at ?? run?.created_at, '-')}</span>
                </div>
                <button
                  type="button"
                  className="pa-mem-btn"
                  data-testid={`pa.mem.run-replay.${runId}`}
                  onClick={() => void openReplay(runId)}
                >
                  查看回放
                </button>
              </li>
            );
          })}
        </ul>
      </section>

      {replay ? (
        <section className="pa-mem-card pa-mem-replay" data-testid="pa.mem.replay-box">
          <div className="pa-mem-budget-row">
            <h4 className="pa-mem-card-title">运行回放：{replay.runId}</h4>
            <button type="button" className="pa-mem-btn" onClick={() => setReplay(null)}>关闭回放</button>
          </div>
          {replay.loading ? <p className="pa-mem-muted">正在读取回放…</p> : null}
          {replay.error ? (
            <>
              <div className="pa-mem-error">{replay.error}</div>
              <p className="pa-mem-muted">运行回执摘要：{asText(replayRun ?? replay.runId)}</p>
            </>
          ) : null}
          {replay.data ? (
            <>
              <p>运行结果：{asText(replay.data.outcome, '-')}</p>
              <h5>计划步骤</h5>
              <ol>
                {(replay.data.plan ?? replay.data.todos ?? []).map((item, idx) => (
                  <li key={`plan-${idx}`}>{asText(item)}</li>
                ))}
              </ol>
              <h5>工具调用顺序</h5>
              <ol>
                {(replay.data.tool_calls ?? []).map((tool, idx) => {
                  const rec = recordOf(tool);
                  const name = asText(rec.name ?? rec.tool_name ?? tool);
                  const args = rec.args !== undefined ? asText(rec.args) : '';
                  return <li key={`tool-${idx}`}>{name}{args ? ` · ${args}` : ''}</li>;
                })}
              </ol>
            </>
          ) : null}
        </section>
      ) : null}

      <section className="pa-mem-card" data-testid="pa.mem.inbox">
        <h4 className="pa-mem-card-title">待巩固收件箱（inbox）</h4>
        <p className="pa-mem-muted">
          共 {asText(inboxStats.total_entries, String(inbox.length))} 条 · 未归并 {asText(inboxStats.unmerged_entries, '0')} 条
        </p>
        {inbox.length === 0 ? <p className="pa-mem-muted">收件箱暂无待巩固素材</p> : null}
        <ul className="pa-mem-inbox-list">
          {inbox.map((item, idx) => {
            const rec = recordOf(item);
            return (
              <li key={`${asText(rec.entry_id ?? rec.run_id, 'inbox')}-${idx}`} className="pa-mem-inbox-item">
                <span className="pa-mem-chip">{asText(rec.kind, '素材')}</span>
                <span>{asText(rec.content ?? item)}</span>
              </li>
            );
          })}
        </ul>
      </section>

      {modal ? (
        <div className="pa-mem-modal-backdrop">
          <div className="pa-mem-modal" role="dialog" aria-modal="true" data-testid="pa.mem.confirm-modal">
            <h4 className="pa-mem-card-title">{modal.kind === 'revise' ? '确认修订记忆条目' : '确认标为存疑'}</h4>
            <p className="pa-mem-muted">条目 ID：{modal.entry.memory_id}（确认后才会提交到后端）</p>
            {modal.kind === 'revise' ? (
              <label className="pa-mem-field">
                <span>修订后内容</span>
                <textarea
                  className="pa-mem-textarea"
                  data-testid="pa.mem.modal-content"
                  value={modalContent}
                  rows={4}
                  onChange={(e) => setModalContent(e.target.value)}
                />
              </label>
            ) : null}
            <label className="pa-mem-field">
              <span>原因（必填）</span>
              <input
                type="text"
                className="pa-mem-input"
                data-testid="pa.mem.modal-reason"
                placeholder="请填写修订或标存疑的原因"
                value={modalReason}
                onChange={(e) => setModalReason(e.target.value)}
              />
            </label>
            {modalError ? <div className="pa-mem-error" data-testid="pa.mem.modal-error">{modalError}</div> : null}
            <div className="pa-mem-modal-actions">
              <button
                type="button"
                className="pa-mem-btn"
                data-testid="pa.mem.modal-cancel"
                disabled={modalSubmitting}
                onClick={closeModal}
              >
                取消
              </button>
              <button
                type="button"
                className="pa-mem-btn pa-mem-btn-primary"
                data-testid="pa.mem.modal-ok"
                disabled={modalSubmitting}
                onClick={() => void submitModal()}
              >
                确认
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
