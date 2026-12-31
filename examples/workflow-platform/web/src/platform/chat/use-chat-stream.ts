import { useCallback, useEffect, useRef, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import {
  cancelAgentRun,
  getActiveRun,
  getThreadState,
  streamAgentChat,
  subscribeRunStream,
} from '../api-runtime';
import type { StreamEventPayload } from '../api-runtime';
import { listAgentChatRuns } from '../api-approvals';
import { initialChatStreamState, reduceChatEvent } from './chat-events';
import type { ChatMessageItem, ChatStreamState } from './chat-events';

export interface UseChatStreamOptions {
  apiBase?: string;
  authFetch?: typeof fetch;
}

function isAbortError(err: unknown): boolean {
  return Boolean(err && typeof err === 'object' && (err as { name?: string }).name === 'AbortError');
}

function snapshotMessages(raw: Array<Record<string, unknown>>): ChatMessageItem[] {
  const result: ChatMessageItem[] = [];
  for (const item of raw) {
    const roleRaw = typeof item.role === 'string' ? item.role : '';
    const text = typeof item.content === 'string' ? item.content : '';
    if (!text || roleRaw === 'tool') continue;
    const role = roleRaw === 'user' ? 'user' : roleRaw === 'subagent' ? 'subagent' : 'main';
    result.push({
      id: typeof item.id === 'string' && item.id ? item.id : `hist-${result.length}`,
      role,
      text,
      agentName: role === 'subagent' ? 'subagent' : 'main',
      completed: true,
    });
  }
  return result;
}

export function useChatStream(options: UseChatStreamOptions = {}) {
  const [state, setState] = useState<ChatStreamState>(() => initialChatStreamState());
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const optsRef = useRef(options);
  optsRef.current = options;
  const localAbortRef = useRef<AbortController | null>(null);
  const threadIdRef = useRef<string | null>(null);
  const runIdRef = useRef<string | null>(null);
  const lastSeqRef = useRef(0);
  const mountedRef = useRef(true);

  const detachLocalStream = useCallback(() => {
    if (localAbortRef.current) {
      localAbortRef.current.abort();
      localAbortRef.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      detachLocalStream();
    };
  }, [detachLocalStream]);

  const handleEvent = useCallback((event: StreamEventPayload) => {
    if (event.seq > lastSeqRef.current) lastSeqRef.current = event.seq;
    if (event.type === 'run.started' && typeof event.data.run_id === 'string') {
      runIdRef.current = event.data.run_id;
    }
    setState((prev) => reduceChatEvent(prev, event));
  }, []);

  const runStreamWithAbort = useCallback(
    async (task: (signal: AbortSignal) => Promise<void>) => {
      detachLocalStream();
      const controller = new AbortController();
      localAbortRef.current = controller;
      setConnectionError(null);
      try {
        await task(controller.signal);
      } catch (err) {
        if (controller.signal.aborted || isAbortError(err)) return;
        if (mountedRef.current) {
          setConnectionError(err instanceof Error ? err.message : '流式连接中断, 请点击重试继续接收');
        }
      }
    },
    [detachLocalStream],
  );

  const start = useCallback(
    async (input: string, threadIdOverride?: string, requestId?: string) => {
      const threadId = threadIdOverride ?? threadIdRef.current;
      if (!threadId || !input.trim()) return;
      threadIdRef.current = threadId;
      lastSeqRef.current = 0;
      runIdRef.current = null;
      const userMsg: ChatMessageItem = {
        id: `local-user-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        role: 'user',
        text: input,
        agentName: 'user',
        completed: true,
      };
      setState((prev) => ({
        ...prev,
        messages: [...prev.messages, userMsg],
        runId: null,
        status: 'running',
        lastSeq: 0,
        error: null,
        outputSummary: null,
        interrupts: [],
      }));
      const rid = requestId ?? `req_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
      await runStreamWithAbort((signal) =>
        streamAgentChat(threadId, input, rid, {
          onEvent: handleEvent,
          signal,
          apiBase: optsRef.current.apiBase ?? DEFAULT_API_BASE,
          authFetch: optsRef.current.authFetch,
        }),
      );
    },
    [handleEvent, runStreamWithAbort],
  );

  const resumeStream = useCallback(async () => {
    const runId = runIdRef.current;
    if (!runId) {
      setConnectionError('暂无可重连的运行记录, 请重新发送消息');
      return;
    }
    await runStreamWithAbort((signal) =>
      subscribeRunStream(runId, {
        onEvent: handleEvent,
        lastEventId: lastSeqRef.current,
        signal,
        apiBase: optsRef.current.apiBase ?? DEFAULT_API_BASE,
        authFetch: optsRef.current.authFetch,
      }),
    );
  }, [handleEvent, runStreamWithAbort]);

  const resumeRunStream = useCallback(
    async (runIdOverride?: string) => {
      const targetRunId = runIdOverride ?? runIdRef.current;
      if (!targetRunId) {
        setConnectionError('暂无可恢复的审批运行记录, 请先选择会话');
        return;
      }
      runIdRef.current = targetRunId;
      await runStreamWithAbort((signal) =>
        subscribeRunStream(targetRunId, {
          onEvent: handleEvent,
          lastEventId: lastSeqRef.current,
          signal,
          apiBase: optsRef.current.apiBase ?? DEFAULT_API_BASE,
          authFetch: optsRef.current.authFetch,
        }),
      );
    },
    [handleEvent, runStreamWithAbort],
  );

  const resetState = useCallback(
    (threadId: string | null) => {
      detachLocalStream();
      threadIdRef.current = threadId;
      runIdRef.current = null;
      lastSeqRef.current = 0;
      setConnectionError(null);
      setState(initialChatStreamState());
    },
    [detachLocalStream],
  );

  const selectThreadState = useCallback(
    async (threadId: string) => {
      resetState(threadId);
      const opts = optsRef.current;
      const base = opts.apiBase ?? DEFAULT_API_BASE;
      try {
        const snap = await getThreadState(threadId, base, opts.authFetch);
        if (threadIdRef.current !== threadId) return;
        setState((prev) => ({
          ...prev,
          messages: snapshotMessages(snap.messages),
          todos: snap.todos,
          interrupts: snap.interrupts,
          status: snap.interrupts.length > 0 ? 'interrupted' : prev.status,
        }));
        const active = await getActiveRun(threadId, base, opts.authFetch);
        if (threadIdRef.current !== threadId) return;
        if (!active) {
          if (snap.interrupts.length > 0) {
            try {
              const recent = await listAgentChatRuns({ thread_id: threadId, limit: 20 }, base, opts.authFetch);
              if (threadIdRef.current !== threadId) return;
              const pendingRun = recent.find((r) => r.status === 'interrupted') ?? recent[0];
              if (pendingRun?.run_id) {
                runIdRef.current = pendingRun.run_id;
                setState((prev) => ({ ...prev, runId: pendingRun.run_id, status: 'interrupted' }));
              }
            } catch {
              // Listing recent runs for an interrupted thread is best-effort.
            }
          }
          return;
        }
        runIdRef.current = active.run_id;
        lastSeqRef.current = 0;
        setState((prev) => ({ ...prev, runId: active.run_id, status: 'running' }));
        await runStreamWithAbort((signal) =>
          subscribeRunStream(active.run_id, {
            onEvent: handleEvent,
            lastEventId: 0,
            signal,
            apiBase: base,
            authFetch: opts.authFetch,
          }),
        );
      } catch (err) {
        if (threadIdRef.current !== threadId || isAbortError(err)) return;
        setConnectionError(err instanceof Error ? err.message : '加载会话状态失败');
      }
    },
    [handleEvent, resetState, runStreamWithAbort],
  );

  const stopRun = useCallback(async () => {
    const runId = runIdRef.current;
    if (!runId) return;
    try {
      await cancelAgentRun(runId, optsRef.current.apiBase ?? DEFAULT_API_BASE, optsRef.current.authFetch);
    } catch (err) {
      if (mountedRef.current) {
        setConnectionError(err instanceof Error ? err.message : '停止运行失败');
      }
    }
  }, []);

  return {
    state,
    connectionError,
    start,
    resumeStream,
    resumeRunStream,
    selectThreadState,
    resetState,
    detachLocalStream,
    stopRun,
    bindThread: (threadId: string | null) => {
      threadIdRef.current = threadId;
    },
  };
}
