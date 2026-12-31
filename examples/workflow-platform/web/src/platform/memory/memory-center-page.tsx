import { useCallback, useEffect, useRef, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError } from '../api-client';
import type { IdentitySelection } from '../../identity';
import { useIdentityState } from '../../workflow-designer/use-identity-state';
import '../../styles/platform-memory-center.css';
import { fetchMemoryOverview } from './api-memory';
import type { MemoryOverview } from './api-memory';
import { parseFocusTarget } from './memory-utils';
import type { MemorySelection } from './memory-utils';
import { SessionMemoryView } from './session-memory-view';
import { UserMemoryView } from './user-memory-view';
import { SceneMemoryView } from './scene-memory-view';

export interface MemoryCenterPageProps {
  identity?: IdentitySelection;
  authFetch?: typeof fetch;
  permissions?: string[];
  initialSceneId?: string;
  apiBase?: string;
}

const FOCUS_STORAGE_KEY = 'pa.memory.focus';
export const MEMORY_FOCUS_EVENT = 'pa.memory.focus';

export function MemoryCenterPage(props: MemoryCenterPageProps) {
  const fallbackIdentity = useIdentityState();
  const authFetch = props.authFetch ?? fallbackIdentity.authFetch;
  const permissions = props.permissions ?? fallbackIdentity.permissions;
  const apiBase = props.apiBase ?? DEFAULT_API_BASE;
  const currentUserId = props.identity?.userId ?? fallbackIdentity.identity.userId;
  const identityHeaders = props.identity?.headers ?? fallbackIdentity.identity.headers;
  const identityKey = `${JSON.stringify(identityHeaders)}|${currentUserId}`;

  const [overview, setOverview] = useState<MemoryOverview | null>(null);
  const [selected, setSelected] = useState<MemorySelection | null>(null);
  const [initialFilePath, setInitialFilePath] = useState<string | undefined>(undefined);
  const [treeError, setTreeError] = useState<string | null>(null);
  const [refreshToken, setRefreshToken] = useState(0);
  const autoPickedRef = useRef(false);
  const initialSceneAppliedRef = useRef(false);
  const focusHandledRef = useRef(false);
  const overviewSeqRef = useRef(0);
  const prevIdentityKeyRef = useRef(identityKey);

  const effectiveUserId = currentUserId || 'local-user';

  const applyFocusFromStorage = useCallback((): boolean => {
    let raw: string | null = null;
    try {
      raw = window.sessionStorage.getItem(FOCUS_STORAGE_KEY);
      if (raw !== null) window.sessionStorage.removeItem(FOCUS_STORAGE_KEY);
    } catch {
      return false;
    }
    const focus = parseFocusTarget(raw);
    if (!focus) return false;
    autoPickedRef.current = true;
    if (focus.kind === 'file') {
      setSelected({ kind: 'user', id: focus.id || effectiveUserId });
      setInitialFilePath(focus.filePath);
      return true;
    }
    if (!focus.id && focus.kind !== 'user') return false;
    setSelected({ kind: focus.kind, id: focus.id || effectiveUserId });
    if (focus.filePath) setInitialFilePath(focus.filePath);
    return true;
  }, [effectiveUserId]);

  useEffect(() => {
    if (!focusHandledRef.current) {
      focusHandledRef.current = true;
      applyFocusFromStorage();
    }
    const onExternalFocus = () => {
      applyFocusFromStorage();
    };
    window.addEventListener('hashchange', onExternalFocus);
    window.addEventListener(MEMORY_FOCUS_EVENT, onExternalFocus);
    return () => {
      window.removeEventListener('hashchange', onExternalFocus);
      window.removeEventListener(MEMORY_FOCUS_EVENT, onExternalFocus);
    };
  }, [applyFocusFromStorage]);

  const loadOverview = useCallback(async () => {
    const seq = overviewSeqRef.current + 1;
    overviewSeqRef.current = seq;
    try {
      const data = await fetchMemoryOverview(apiBase, authFetch);
      if (seq !== overviewSeqRef.current) return;
      setOverview(data ?? {});
      setTreeError(null);
    } catch (err) {
      if (seq !== overviewSeqRef.current) return;
      setTreeError(err instanceof PlatformApiError ? err.messageZh : '记忆中心总览加载失败');
    }
  }, [apiBase, authFetch]);

  useEffect(() => {
    void loadOverview();
  }, [loadOverview]);

  useEffect(() => {
    if (prevIdentityKeyRef.current === identityKey) return;
    prevIdentityKeyRef.current = identityKey;
    overviewSeqRef.current += 1;
    autoPickedRef.current = false;
    initialSceneAppliedRef.current = false;
    setSelected(null);
    setInitialFilePath(undefined);
    setOverview(null);
    setTreeError(null);
    setRefreshToken((n) => n + 1);
    void loadOverview();
  }, [identityKey, loadOverview]);

  const sessions = overview?.sessions ?? [];
  const userIds = overview?.user_ids ?? overview?.users ?? [];
  const sceneIds = overview?.scene_ids ?? overview?.scenes ?? [];

  useEffect(() => {
    if (!overview || autoPickedRef.current) return;
    if (props.initialSceneId && !initialSceneAppliedRef.current) {
      initialSceneAppliedRef.current = true;
      autoPickedRef.current = true;
      setSelected({ kind: 'scene', id: props.initialSceneId });
      return;
    }
    if (selected) return;
    autoPickedRef.current = true;
    if (sessions.length > 0) {
      setSelected({ kind: 'session', id: sessions[0].thread_id });
    } else if (userIds.length > 0) {
      setSelected({ kind: 'user', id: userIds[0] });
    } else if (sceneIds.length > 0) {
      setSelected({ kind: 'scene', id: sceneIds[0] });
    }
  }, [overview, props.initialSceneId, selected, sessions, userIds, sceneIds]);

  const pickNode = (kind: MemorySelection['kind'], id: string) => {
    autoPickedRef.current = true;
    setInitialFilePath(undefined);
    setSelected({ kind, id });
  };

  const handleRefresh = () => {
    void loadOverview();
    setRefreshToken((n) => n + 1);
  };

  const canEdit = permissions.includes('edit');

  return (
    <div className="pa-mem-center" data-testid="pa.view.memory">
      <header className="pa-mem-page-head">
        <div>
          <h2 className="pa-mem-page-title">记忆中心</h2>
          <p className="pa-mem-subtitle">分层查看与管理会话记忆、个人记忆与场景共享记忆</p>
        </div>
        <button type="button" className="pa-mem-btn" data-testid="pa.mem.refresh" onClick={handleRefresh}>
          刷新
        </button>
      </header>

      <div className="pa-mem-layout">
        <aside className="pa-mem-tree" data-testid="pa.mem.tree">
          <section className="pa-mem-tree-group">
            <h3 className="pa-mem-tree-title">会话记忆</h3>
            {sessions.length === 0 ? <p className="pa-mem-muted">暂无会话记忆</p> : null}
            {sessions.map((s) => {
              const active = selected?.kind === 'session' && selected.id === s.thread_id;
              return (
                <button
                  key={s.thread_id}
                  type="button"
                  className={`pa-mem-node${active ? ' pa-mem-node-active' : ''}`}
                  data-testid={`pa.mem.node.session.${s.thread_id}`}
                  onClick={() => pickNode('session', s.thread_id)}
                >
                  <span className="pa-mem-node-main">{s.title || s.agent_id || s.thread_id}</span>
                  <span className="pa-mem-node-sub">{s.scene_id || s.updated_at || s.thread_id}</span>
                </button>
              );
            })}
          </section>

          <section className="pa-mem-tree-group">
            <h3 className="pa-mem-tree-title">个人记忆</h3>
            {userIds.length === 0 ? <p className="pa-mem-muted">暂无个人记忆用户</p> : null}
            {userIds.map((uid) => {
              const active = selected?.kind === 'user' && selected.id === uid;
              return (
                <button
                  key={uid}
                  type="button"
                  className={`pa-mem-node${active ? ' pa-mem-node-active' : ''}`}
                  data-testid={`pa.mem.node.user.${uid}`}
                  onClick={() => pickNode('user', uid)}
                >
                  <span className="pa-mem-node-main">
                    {uid}
                    {uid === effectiveUserId ? <span className="pa-mem-me-tag">（我）</span> : null}
                  </span>
                </button>
              );
            })}
          </section>

          <section className="pa-mem-tree-group">
            <h3 className="pa-mem-tree-title">场景共享记忆</h3>
            {sceneIds.length === 0 ? <p className="pa-mem-muted">暂无场景记忆</p> : null}
            {sceneIds.map((sid) => {
              const active = selected?.kind === 'scene' && selected.id === sid;
              return (
                <button
                  key={sid}
                  type="button"
                  className={`pa-mem-node${active ? ' pa-mem-node-active' : ''}`}
                  data-testid={`pa.mem.node.scene.${sid}`}
                  onClick={() => pickNode('scene', sid)}
                >
                  <span className="pa-mem-node-main">{sid}</span>
                </button>
              );
            })}
          </section>
        </aside>

        <section className="pa-mem-detail">
          {treeError ? (
            <div className="pa-mem-error" data-testid="pa.mem.tree-error">
              {treeError}
              <button type="button" className="pa-mem-btn" onClick={handleRefresh}>重试</button>
            </div>
          ) : null}
          {!treeError && !selected ? (
            <div className="pa-mem-empty-card">
              {overview ? '暂无可查看的记忆节点，请先在对话工作台发起对话或创建场景记忆。' : '正在加载记忆树…'}
            </div>
          ) : null}
          {selected?.kind === 'session' ? (
            <SessionMemoryView
              key={`${identityKey}:${selected.kind}:${selected.id}`}
              threadId={selected.id}
              apiBase={apiBase}
              authFetch={authFetch}
              refreshToken={refreshToken}
            />
          ) : null}
          {selected?.kind === 'user' ? (
            <UserMemoryView
              key={`${identityKey}:${selected.kind}:${selected.id}`}
              userId={selected.id}
              apiBase={apiBase}
              authFetch={authFetch}
              refreshToken={refreshToken}
              initialFilePath={initialFilePath}
            />
          ) : null}
          {selected?.kind === 'scene' ? (
            <SceneMemoryView
              key={`${identityKey}:${selected.kind}:${selected.id}`}
              sceneId={selected.id}
              apiBase={apiBase}
              authFetch={authFetch}
              canEdit={canEdit}
              refreshToken={refreshToken}
            />
          ) : null}
        </section>
      </div>
    </div>
  );
}
