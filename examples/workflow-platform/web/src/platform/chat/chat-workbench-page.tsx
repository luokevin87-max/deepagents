import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import type { IdentitySelection } from '../../identity';
import { useIdentityState } from '../../workflow-designer/use-identity-state';
import { listAgents } from '../api-agents';
import { createRuntimeThread, fetchGatewayStatus, getRuntimeThread, listRuntimeThreads } from '../api-runtime';
import type { GatewayStatus } from '../api-runtime';
import type { AgentSummary, ThreadInfo } from '../types';
import { ChatGatewayBadge } from './chat-gateway-badge';
import { MemoryInspectorPanel } from './memory-inspector-panel';
import { MessageList } from './message-list';
import { SubagentDelegationBlock } from './subagent-delegation-block';
import { HitlApprovalCard } from './hitl-approval-card';
import { ToolCallCard } from './tool-call-card';
import { useChatStream } from './use-chat-stream';
import type { ChatMessageItem, ChatRunStatus } from './chat-events';

export interface ChatWorkbenchPageProps {
  agentId?: string;
  onNavigate?: (path: string) => void;
  identity?: IdentitySelection;
  authFetch?: typeof fetch;
  permissions?: string[];
  apiBase?: string;
}

interface SelectOption {
  value: string;
  label: string;
}

const STATUS_LABELS: Record<ChatRunStatus, string> = {
  idle: '未运行',
  running: '运行中',
  interrupted: '待审批',
  succeeded: '已完成',
  failed: '已失败',
  cancelled: '已取消',
};

function parseSelection(value: string): { agent_id: string; use_draft: boolean; agent_version?: number } {
  if (value.startsWith('ver:')) {
    const rest = value.slice(4);
    const idx = rest.lastIndexOf(':');
    const agentId = idx === -1 ? rest : rest.slice(0, idx);
    const ver = Number(idx === -1 ? '' : rest.slice(idx + 1));
    if (agentId && Number.isInteger(ver) && ver > 0) {
      return { agent_id: agentId, use_draft: false, agent_version: ver };
    }
  }
  const agentId = value.startsWith('draft:') ? value.slice(6) : value;
  return { agent_id: agentId, use_draft: true };
}

function buildAgentOptions(agents: AgentSummary[], preselectAgentId?: string): SelectOption[] {
  const options: SelectOption[] = [];
  for (const agent of agents) {
    const title = agent.title || agent.agent_id;
    const draftRev = agent.draft_revision !== undefined && agent.draft_revision !== null ? agent.draft_revision : 1;
    options.push({ value: `draft:${agent.agent_id}`, label: `${title} · 当前草稿（revision ${draftRev}）` });
    if (agent.latest_version !== undefined && agent.latest_version !== null && Number(agent.latest_version) > 0) {
      options.push({
        value: `ver:${agent.agent_id}:${agent.latest_version}`,
        label: `${title} · 已发布 v${agent.latest_version}（最新）`,
      });
    }
  }
  if (preselectAgentId && !options.some((o) => o.value === `draft:${preselectAgentId}`)) {
    options.unshift({ value: `draft:${preselectAgentId}`, label: `${preselectAgentId} · 当前草稿` });
  }
  return options;
}

function formatTime(raw?: string): string {
  if (!raw) return '';
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return raw.slice(0, 16);
  return date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

export function ChatWorkbenchPage(props: ChatWorkbenchPageProps) {
  const identityState = useIdentityState();
  const authFetch = props.authFetch ?? identityState.authFetch;
  const apiBase = props.apiBase ?? DEFAULT_API_BASE;
  const preselectRef = useRef(props.agentId);
  const focusTargetRef = useRef<string | null>(null);
  preselectRef.current = props.agentId;

  const [agents, setAgents] = useState<AgentSummary[]>([]);
  const [selectValue, setSelectValue] = useState<string>(props.agentId ? `draft:${props.agentId}` : '');
  const [gateway, setGateway] = useState<GatewayStatus | null>(null);
  const [threads, setThreads] = useState<ThreadInfo[]>([]);
  const [currentThread, setCurrentThread] = useState<ThreadInfo | null>(null);
  const [input, setInput] = useState('');
  const [busyAction, setBusyAction] = useState(false);
  const [pageError, setPageError] = useState<string | null>(null);

  const stream = useChatStream({ apiBase, authFetch });
  const isRunning = stream.state.status === 'running';
  const options = useMemo(() => {
    const base = buildAgentOptions(agents, props.agentId);
    if (selectValue.startsWith('ver:') && !base.some((o) => o.value === selectValue)) {
      return [{ value: selectValue, label: `${selectValue}（会话锁定）` }, ...base];
    }
    return base;
  }, [agents, props.agentId, selectValue]);

  const loadThreads = useCallback(async () => {
    try {
      setThreads(await listRuntimeThreads(undefined, apiBase, authFetch));
    } catch {
      // Thread list refresh failure does not block active conversation.
    }
  }, [apiBase, authFetch]);

  useEffect(() => {
    let cancelled = false;
    listAgents(apiBase, authFetch)
      .then((res) => {
        if (cancelled) return;
        setAgents(res.agents);
        setSelectValue((prev) => {
          if (focusTargetRef.current) return focusTargetRef.current;
          if (preselectRef.current) return `draft:${preselectRef.current}`;
          if (prev) return prev;
          const first = buildAgentOptions(res.agents, undefined)[0];
          return first ? first.value : '';
        });
      })
      .catch(() => {
        if (!cancelled && preselectRef.current) setSelectValue(`draft:${preselectRef.current}`);
      });
    fetchGatewayStatus(apiBase, authFetch)
      .then((status) => {
        if (!cancelled) setGateway(status);
      })
      .catch(() => {});
    void loadThreads();
    return () => {
      cancelled = true;
    };
  }, [apiBase, authFetch, loadThreads]);

  useEffect(() => {
    let cancelled = false;
    const onGatewayChanged = () => {
      fetchGatewayStatus(apiBase, authFetch)
        .then((status) => {
          if (!cancelled) setGateway(status);
        })
        .catch(() => {});
    };
    window.addEventListener('pa:gateway-config-changed', onGatewayChanged);
    return () => {
      cancelled = true;
      window.removeEventListener('pa:gateway-config-changed', onGatewayChanged);
    };
  }, [apiBase, authFetch]);

  useEffect(() => {
    if (props.agentId && !focusTargetRef.current) setSelectValue(`draft:${props.agentId}`);
  }, [props.agentId]);

  const focusSeqRef = useRef(0);
  const selectThreadState = stream.selectThreadState;
  useEffect(() => {
    let disposed = false;
    const consumeFocus = async () => {
      const raw = sessionStorage.getItem('pa.chat.focusThread');
      if (!raw) return;
      sessionStorage.removeItem('pa.chat.focusThread');
      let threadId = '';
      try {
        const parsed: unknown = JSON.parse(raw);
        if (parsed && typeof parsed === 'object' && typeof (parsed as { thread_id?: unknown }).thread_id === 'string') {
          threadId = (parsed as { thread_id: string }).thread_id;
        }
      } catch {
        threadId = '';
      }
      if (!threadId) return;
      const seq = ++focusSeqRef.current;
      try {
        const target = await getRuntimeThread(threadId, apiBase, authFetch);
        if (disposed || seq !== focusSeqRef.current) return;
        setCurrentThread(target);
        setSelectValue(target.agent_version === 0 ? `draft:${target.agent_id}` : `ver:${target.agent_id}:${target.agent_version}`);
        setPageError(null);
        void loadThreads();
        await selectThreadState(target.thread_id);
      } catch (err) {
        if (!disposed && seq === focusSeqRef.current) {
          setPageError(err instanceof Error ? err.message : '打开目标会话失败');
        }
      }
    };
    const onFocusEvent = () => {
      void consumeFocus();
    };
    void consumeFocus();
    window.addEventListener('hashchange', onFocusEvent);
    window.addEventListener('pa.chat.focusThread', onFocusEvent);
    return () => {
      disposed = true;
      window.removeEventListener('hashchange', onFocusEvent);
      window.removeEventListener('pa.chat.focusThread', onFocusEvent);
    };
  }, [apiBase, authFetch, loadThreads, selectThreadState]);

  const terminalStatus = stream.state.status;
  useEffect(() => {
    if (terminalStatus === 'succeeded' || terminalStatus === 'failed' || terminalStatus === 'cancelled') {
      void loadThreads();
    }
  }, [terminalStatus, loadThreads]);

  const [focusOption, setFocusOption] = useState<SelectOption | null>(null);

  useEffect(() => {
    const applyStoredFocus = () => {
      try {
        const raw = sessionStorage.getItem('pa.chat.focusAgentBinding');
        if (!raw) return;
        sessionStorage.removeItem('pa.chat.focusAgentBinding');
        const parsed = JSON.parse(raw) as { agent_id?: unknown; use_draft?: unknown; agent_version?: unknown };
        if (!parsed || typeof parsed.agent_id !== 'string' || !parsed.agent_id) return;
        const agentId = parsed.agent_id;
        if (parsed.use_draft === false) {
          const ver = Number(parsed.agent_version);
          if (Number.isInteger(ver) && ver > 0) {
            const value = `ver:${agentId}:${ver}`;
            setFocusOption({ value, label: `${agentId} · 已发布 v${ver}` });
            focusTargetRef.current = value;
            setSelectValue(value);
          }
        } else {
          const value = `draft:${agentId}`;
          setFocusOption({ value, label: `${agentId} · 当前草稿` });
          focusTargetRef.current = value;
          setSelectValue(value);
        }
      } catch {
        // Ignore malformed session storage focus payloads.
      }
    };
    applyStoredFocus();
    window.addEventListener('hashchange', applyStoredFocus);
    return () => window.removeEventListener('hashchange', applyStoredFocus);
  }, []);

  const allSelectOptions = focusOption && !options.some((o) => o.value === focusOption.value)
    ? [...options, focusOption]
    : options;

  const handleSelectThread = async (thread: ThreadInfo) => {
    setCurrentThread(thread);
    setPageError(null);
    setSelectValue(thread.agent_version === 0 ? `draft:${thread.agent_id}` : `ver:${thread.agent_id}:${thread.agent_version}`);
    await stream.selectThreadState(thread.thread_id);
  };

  const handleCreateThread = async (): Promise<ThreadInfo | null> => {
    const binding = parseSelection(selectValue);
    if (!binding.agent_id) {
      setPageError('请先选择要试聊的智能体');
      return null;
    }
    setBusyAction(true);
    try {
      const created = await createRuntimeThread(binding, apiBase, authFetch);
      setCurrentThread(created);
      await loadThreads();
      setPageError(null);
      await stream.selectThreadState(created.thread_id);
      return created;
    } catch (err) {
      setPageError(err instanceof Error ? err.message : '创建会话失败');
      return null;
    } finally {
      setBusyAction(false);
    }
  };

  const handleSend = async () => {
    const text = input.trim();
    if (!text || isRunning || busyAction) return;
    let target = currentThread;
    if (!target) {
      target = await handleCreateThread();
      if (!target) return;
    } else {
      stream.bindThread(target.thread_id);
    }
    setInput('');
    setPageError(null);
    await stream.start(text, target.thread_id);
  };

  const errorText = stream.state.error ?? stream.connectionError ?? pageError;
  const pinLabel = currentThread ? (currentThread.agent_version === 0 ? '草稿' : `v${currentThread.agent_version}`) : '未锁定';
  const allMessages = stream.state.messages;
  const subagentEntries = Object.values(stream.state.subagents);
  const hasFinishedSubagent = subagentEntries.length > 0 && subagentEntries.some((item) => item.status !== 'running');
  let preMessages: ChatMessageItem[] = allMessages;
  let finalMessage: ChatMessageItem | null = null;
  if (hasFinishedSubagent) {
    for (let i = allMessages.length - 1; i >= 0; i -= 1) {
      if (allMessages[i].role === 'main') {
        finalMessage = allMessages[i];
        preMessages = [...allMessages.slice(0, i), ...allMessages.slice(i + 1)];
        break;
      }
    }
  }
  const toolsBlock = stream.state.tools.length > 0 ? (
    <div className="pa-chat-tool-list">
      {stream.state.tools.map((tool) => (
        <ToolCallCard key={tool.toolCallId} tool={tool} />
      ))}
    </div>
  ) : null;

  return (
    <div className="pa-chat-page pa-chat-workbench" data-testid="pa.view.chat">
      <aside className="pa-chat-left">
        <div className="pa-chat-left-head">
          <h2 className="pa-chat-title">对话工作台</h2>
          <ChatGatewayBadge gateway={gateway} onNavigate={props.onNavigate} />
        </div>

        <div className="pa-chat-side-field">
          <label className="pa-chat-label" htmlFor="pa-chat-agent-select">选择智能体</label>
          <select
            id="pa-chat-agent-select"
            className="pa-chat-select"
            data-testid="pa.chat.agent-select"
            value={selectValue}
            onChange={(e) => { focusTargetRef.current = null; setSelectValue(e.target.value); }}
          >
            {options.length === 0 ? <option value="">暂无智能体 (请先在智能体管理创建)</option> : null}
            {allSelectOptions.map((opt) => (
              <option key={opt.value} value={opt.value}>{opt.label}</option>
            ))}
          </select>
        </div>

        <button
          type="button"
          className="wf-btn wf-btn-primary pa-chat-new-btn"
          data-testid="pa.chat.new-thread"
          disabled={busyAction || !selectValue}
          onClick={() => void handleCreateThread()}
        >
          新建会话
        </button>

        <div className="pa-chat-thread-list" data-testid="pa.chat.thread-list">
          {threads.length === 0 ? <div className="pa-chat-side-empty">暂无历史会话</div> : null}
          {threads.map((t) => (
            <button
              key={t.thread_id}
              type="button"
              className={`pa-chat-thread-item${currentThread?.thread_id === t.thread_id ? ' is-active' : ''}`}
              data-testid={`pa.chat.thread.${t.thread_id}`}
              onClick={() => void handleSelectThread(t)}
            >
              <span className="pa-chat-thread-name">{t.title || t.agent_id}</span>
              <span className="pa-chat-thread-meta">
                {t.agent_version === 0 ? '草稿' : `v${t.agent_version}`} · {formatTime(t.updated_at)}
              </span>
            </button>
          ))}
        </div>
      </aside>

      <section className="pa-chat-center">
        <header className="pa-chat-center-head">
          <div className="pa-chat-current-info">
            <strong>{currentThread ? currentThread.title || currentThread.agent_id : '未选择会话 (发送时自动创建)'}</strong>
            <span className="pa-chat-pin-tag">会话锁定: {pinLabel}</span>
          </div>
          <span className={`pa-chat-status pa-chat-status-${stream.state.status}`} data-testid="pa.chat.status">
            {STATUS_LABELS[stream.state.status]}
          </span>
        </header>

        {errorText ? (
          <div className="pa-chat-error" data-testid="pa.chat.error" role="alert">
            <span>{errorText}</span>
            <button type="button" className="wf-btn pa-chat-retry-btn" data-testid="pa.chat.retry" onClick={() => void stream.resumeStream()}>
              重试
            </button>
          </div>
        ) : null}

        {stream.state.status === 'interrupted' ? (
          <div className="pa-chat-interrupted-banner" data-testid="pa.chat.interrupted-banner" role="status">
            运行已挂起, 等待人工审批 ({stream.state.interrupts.length} 项待审批中断)。
          </div>
        ) : null}

        {stream.state.interrupts.length > 0 ? (
          <HitlApprovalCard
            interrupts={stream.state.interrupts}
            runId={stream.state.runId}
            threadId={currentThread?.thread_id ?? null}
            authFetch={authFetch}
            apiBase={apiBase}
            runStatus={stream.state.status}
            onSubmitted={async (info) => {
              await stream.resumeRunStream(info.runId);
            }}
            onOpenGovernance={() => {
              window.location.hash = '#/governance';
            }}
          />
        ) : null}

        {stream.state.todos.length > 0 ? (
          <div className="pa-chat-todos" data-testid="pa.chat.todos">
            <div className="pa-chat-todos-title">计划清单</div>
            <ul>
              {stream.state.todos.map((todo, idx) => (
                <li key={`${String(todo.content)}-${idx}`}>
                  <span className="pa-todo-status">{String(todo.status ?? 'pending')}</span>
                  <span>{String(todo.content ?? '')}</span>
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        <div className="pa-chat-messages" data-testid="pa.chat.messages">
          {finalMessage ? (
            <>
              {preMessages.length > 0 ? <MessageList messages={preMessages} /> : null}
              <SubagentDelegationBlock subagents={stream.state.subagents} messages={allMessages} />
              {toolsBlock}
              <MessageList messages={[finalMessage]} />
            </>
          ) : (
            <>
              <MessageList messages={allMessages} />
              <SubagentDelegationBlock subagents={stream.state.subagents} messages={allMessages} />
              {toolsBlock}
            </>
          )}
        </div>

        <footer className="pa-chat-composer">
          <textarea
            className="pa-chat-textarea"
            data-testid="pa.chat.input"
            rows={3}
            placeholder="输入消息, Enter 发送, Shift+Enter 换行。试试: 制定计划 / 调用工具 / 记住: 偏好蓝色"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                void handleSend();
              }
            }}
          />
          <div className="pa-chat-composer-actions">
            <button
              type="button"
              className="wf-btn wf-btn-primary"
              data-testid="pa.chat.send"
              disabled={isRunning || busyAction || !input.trim()}
              onClick={() => void handleSend()}
            >
              发送
            </button>
            <button
              type="button"
              className="wf-btn pa-chat-stop-btn"
              data-testid="pa.chat.stop"
              disabled={!isRunning}
              onClick={() => void stream.stopRun()}
            >
              停止
            </button>
          </div>
        </footer>
      </section>

      <MemoryInspectorPanel usage={stream.state.usage} />
    </div>
  );
}
