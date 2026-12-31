import { useEffect, useMemo, useState } from 'react';
import { PlatformApiError } from '../api-client';
import { fetchUserMemory } from './api-memory';
import type { UserMemoryFile } from './api-memory';

export interface UserMemoryViewProps {
  userId: string;
  apiBase: string;
  authFetch?: typeof fetch;
  refreshToken?: number;
  initialFilePath?: string;
}

export function UserMemoryView({ userId, apiBase, authFetch, refreshToken = 0, initialFilePath }: UserMemoryViewProps) {
  const [files, setFiles] = useState<UserMemoryFile[]>([]);
  const [selectedPath, setSelectedPath] = useState<string>('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchUserMemory(apiBase, userId, authFetch)
      .then((data) => {
        if (cancelled) return;
        const nextFiles = data?.files ?? [];
        setFiles(nextFiles);
        setSelectedPath((prev) => {
          if (initialFilePath && nextFiles.some((f) => f.path === initialFilePath)) return initialFilePath;
          if (prev && nextFiles.some((f) => f.path === prev)) return prev;
          return nextFiles[0]?.path ?? '';
        });
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof PlatformApiError ? err.messageZh : '个人记忆加载失败');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, userId, authFetch, refreshToken, initialFilePath]);

  const selected = useMemo(
    () => files.find((f) => f.path === selectedPath) ?? files[0] ?? null,
    [files, selectedPath],
  );

  return (
    <div className="pa-mem-view" data-testid="pa.mem.view.user">
      <div className="pa-mem-view-head">
        <h3 className="pa-mem-title">个人记忆 · {userId}</h3>
        <p className="pa-mem-subtitle">跨会话长期记忆文件（仅本人或管理员可见）</p>
      </div>
      {loading ? <p className="pa-mem-muted">正在加载个人记忆…</p> : null}
      {error ? <div className="pa-mem-error" data-testid="pa.mem.error">{error}</div> : null}
      {!loading && !error && files.length === 0 ? (
        <p className="pa-mem-empty">该用户暂无个人记忆文件</p>
      ) : null}
      {files.length > 0 ? (
        <div className="pa-mem-user-split">
          <div className="pa-mem-file-list" role="list" aria-label="个人记忆文件列表">
            {files.map((file, idx) => {
              const active = selected?.path === file.path;
              return (
                <button
                  key={file.path}
                  type="button"
                  className={`pa-mem-file-btn${active ? ' pa-mem-file-btn-active' : ''}`}
                  data-testid={`pa.mem.file.${idx}`}
                  data-path={file.path}
                  onClick={() => setSelectedPath(file.path)}
                >
                  {file.path}
                </button>
              );
            })}
          </div>
          <div className="pa-mem-file-detail">
            {selected ? (
              <>
                <div className="pa-mem-file-stats" data-testid="pa.mem.file-stats">
                  共 {selected.chars} 字符 / {selected.lines} 行
                </div>
                <pre className="pa-mem-pre" data-testid="pa.mem.file-content">{selected.content}</pre>
              </>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}
