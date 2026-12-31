import type { InterruptItem, MemoryUsageData } from '../types';

export type ChatMessageRole = 'main' | 'subagent' | 'user';

export interface ChatMessageItem {
  id: string;
  role: ChatMessageRole;
  text: string;
  agentName: string;
  completed: boolean;
  subagentId?: string;
}

export interface ToolCallItem {
  toolCallId: string;
  name: string;
  argsRedacted: Record<string, unknown>;
  status: string;
  summaryRedacted: string;
  durationMs: number;
  agentName?: string;
  subagentId?: string;
}

export type ChatRunStatus = 'idle' | 'running' | 'interrupted' | 'succeeded' | 'failed' | 'cancelled';

export interface ChatStreamState {
  messages: ChatMessageItem[];
  tools: ToolCallItem[];
  subagents: Record<string, { name: string; status: string; durationMs?: number }>;
  runId: string | null;
  status: ChatRunStatus;
  lastSeq: number;
  error: string | null;
  outputSummary: string | null;
  usage: MemoryUsageData | null;
  interrupts: InterruptItem[];
  todos: Array<Record<string, unknown>>;
}

export interface ReducerStreamEvent {
  seq?: number;
  type: string;
  data: Record<string, unknown>;
}

export function initialChatStreamState(): ChatStreamState {
  return {
    messages: [],
    tools: [],
    subagents: {},
    runId: null,
    status: 'idle',
    lastSeq: 0,
    error: null,
    outputSummary: null,
    usage: null,
    interrupts: [],
    todos: [],
  };
}

function str(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function num(value: unknown, fallback = 0): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function messageRole(value: unknown): 'main' | 'subagent' {
  return value === 'subagent' ? 'subagent' : 'main';
}

function upsertMessage(state: ChatStreamState, item: ChatMessageItem, appendText: boolean): ChatMessageItem[] {
  const idx = state.messages.findIndex((m) => m.id === item.id);
  if (idx === -1) return [...state.messages, item];
  const existing = state.messages[idx];
  if (existing.completed && !item.completed) return state.messages;
  const subagentId = item.subagentId ?? existing.subagentId;
  const merged: ChatMessageItem = item.completed
    ? { ...existing, ...item, text: item.text, completed: true, ...(subagentId ? { subagentId } : {}) }
    : {
        ...existing,
        text: appendText ? existing.text + item.text : item.text,
        agentName: item.agentName || existing.agentName,
        ...(subagentId ? { subagentId } : {}),
      };
  return [...state.messages.slice(0, idx), merged, ...state.messages.slice(idx + 1)];
}

function subagentIdOf(data: Record<string, unknown>): string | undefined {
  const value = str(data.subagent_id);
  return value || undefined;
}

function reduceDelta(state: ChatStreamState, data: Record<string, unknown>): ChatMessageItem[] {
  const messageId = str(data.message_id, `msg-${state.lastSeq || state.messages.length}`);
  const existing = state.messages.find((m) => m.id === messageId);
  if (existing?.completed) return state.messages;
  const subagentId = subagentIdOf(data);
  return upsertMessage(
    state,
    {
      id: messageId,
      role: messageRole(data.role),
      text: str(data.text),
      agentName: str(data.agent_name, 'main'),
      completed: false,
      ...(subagentId ? { subagentId } : {}),
    },
    true,
  );
}

function reduceCompleted(state: ChatStreamState, data: Record<string, unknown>): ChatMessageItem[] {
  const messageId = str(data.message_id, `msg-${state.lastSeq || state.messages.length}`);
  const subagentId = subagentIdOf(data);
  return upsertMessage(
    state,
    {
      id: messageId,
      role: messageRole(data.role),
      text: str(data.text),
      agentName: str(data.agent_name, 'main'),
      completed: true,
      ...(subagentId ? { subagentId } : {}),
    },
    false,
  );
}

type SubagentSpans = Record<string, { name: string; status: string; durationMs?: number }>;

function inferToolOwner(subagents?: SubagentSpans): string {
  const running = Object.values(subagents ?? {}).find((s) => s.status === 'running');
  return running ? running.name : 'main';
}

function reduceToolStarted(tools: ToolCallItem[], data: Record<string, unknown>, subagents?: SubagentSpans): ToolCallItem[] {
  const toolCallId = str(data.tool_call_id, str(data.id));
  if (!toolCallId) return tools;
  const existing = tools.find((t) => t.toolCallId === toolCallId);
  const subagentId = subagentIdOf(data) ?? existing?.subagentId;
  const spanName = subagentId ? subagents?.[subagentId]?.name : undefined;
  const explicitOwner = str(data.agent_name) || (spanName && spanName !== 'subagent' ? spanName : '');
  const item: ToolCallItem = {
    toolCallId,
    name: str(data.name, existing?.name ?? ''),
    argsRedacted: isRecord(data.args_redacted) ? data.args_redacted : (existing?.argsRedacted ?? {}),
    status: existing?.status === 'running' || !existing ? str(data.status, 'running') : existing.status,
    summaryRedacted: existing?.summaryRedacted ?? '',
    durationMs: existing?.durationMs ?? 0,
    // Backend tool.started now carries explicit agent_name/subagent_id; keep legacy active-span inference fallback.
    agentName: explicitOwner || existing?.agentName || inferToolOwner(subagents),
    ...(subagentId ? { subagentId } : {}),
  };
  return existing ? tools.map((t) => (t.toolCallId === toolCallId ? item : t)) : [...tools, item];
}

function reduceToolFinished(tools: ToolCallItem[], data: Record<string, unknown>): ToolCallItem[] {
  const toolCallId = str(data.tool_call_id, str(data.id));
  if (!toolCallId) return tools;
  const existing = tools.find((t) => t.toolCallId === toolCallId);
  const subagentId = subagentIdOf(data) ?? existing?.subagentId;
  const item: ToolCallItem = {
    toolCallId,
    name: str(data.name, existing?.name ?? ''),
    argsRedacted: existing?.argsRedacted ?? (isRecord(data.args_redacted) ? data.args_redacted : {}),
    status: str(data.status, 'success'),
    summaryRedacted: str(data.summary_redacted),
    durationMs: num(data.duration_ms, 0),
    agentName: str(data.agent_name) || existing?.agentName || 'main',
    ...(subagentId ? { subagentId } : {}),
  };
  return existing ? tools.map((t) => (t.toolCallId === toolCallId ? item : t)) : [...tools, item];
}

function mergeInterrupts(prev: InterruptItem[], raw: unknown): InterruptItem[] {
  const list = Array.isArray(raw) ? raw.filter(isRecord) : [];
  const merged = new Map<string, InterruptItem>();
  for (const item of [...prev, ...list]) {
    const id = str(item.id);
    if (!id) continue;
    merged.set(id, {
      id,
      action_requests: Array.isArray(item.action_requests) ? (item.action_requests as Array<Record<string, unknown>>) : [],
      review_configs: Array.isArray(item.review_configs) ? (item.review_configs as Array<Record<string, unknown>>) : [],
    });
  }
  return Array.from(merged.values());
}

function closePartialMessages(messages: ChatMessageItem[]): ChatMessageItem[] {
  return messages.map((m) => (m.completed ? m : { ...m, completed: true }));
}

function closeRunningSubagents(subagents: SubagentSpans, status: string): SubagentSpans {
  const next: SubagentSpans = {};
  for (const [id, info] of Object.entries(subagents ?? {})) {
    next[id] = info.status === 'running' ? { ...info, status } : info;
  }
  return next;
}

function reduceUsage(prev: MemoryUsageData | null, data: Record<string, unknown>): MemoryUsageData {
  const next: MemoryUsageData = {
    loaded_skills: Array.isArray(data.loaded_skills) ? data.loaded_skills.map(String) : (prev?.loaded_skills ?? []),
    injected_bytes: num(data.injected_bytes, prev?.injected_bytes ?? 0),
    read_memory_paths: Array.isArray(data.read_memory_paths) ? data.read_memory_paths.map(String) : (prev?.read_memory_paths ?? []),
  };
  for (const key of [
    'total_tokens',
    'cost_usd',
    'model_call_run_limit',
    'model_calls_used',
    'tool_call_run_limit',
    'tool_calls_used',
    'max_total_tokens',
    'max_cost_usd',
  ] as const) {
    if (typeof data[key] === 'number') {
      (next as unknown as Record<string, number>)[key] = data[key] as number;
    } else if (prev && prev[key] !== undefined) {
      (next as unknown as Record<string, number>)[key] = prev[key] as number;
    }
  }
  return next;
}

export function reduceChatEvent(state: ChatStreamState, event: ReducerStreamEvent): ChatStreamState {
  if (typeof event.seq === 'number' && event.seq > 0 && event.seq <= state.lastSeq) return state;
  const lastSeq = typeof event.seq === 'number' && event.seq > state.lastSeq ? event.seq : state.lastSeq;
  const base: ChatStreamState = { ...state, lastSeq };
  const d = event.data ?? {};

  switch (event.type) {
    case 'message.delta':
      return { ...base, messages: reduceDelta(base, d) };
    case 'message.completed':
      return { ...base, messages: reduceCompleted(base, d) };
    case 'tool.started':
      return { ...base, tools: reduceToolStarted(base.tools, d, base.subagents) };
    case 'tool.finished':
      return { ...base, tools: reduceToolFinished(base.tools, d) };
    case 'subagent.started':
    case 'subagent.finished': {
      const subId = str(d.subagent_id, str(d.id, 'subagent'));
      const prev = base.subagents[subId];
      return {
        ...base,
        subagents: {
          ...base.subagents,
          [subId]: {
            name: str(d.name, prev?.name ?? subId),
            status: str(d.status, event.type === 'subagent.started' ? 'running' : 'succeeded'),
            ...(typeof d.duration_ms === 'number' ? { durationMs: d.duration_ms } : prev?.durationMs !== undefined ? { durationMs: prev.durationMs } : {}),
          },
        },
      };
    }
    case 'memory.usage':
      return { ...base, usage: reduceUsage(base.usage, d) };
    case 'run.started':
      // New turn: drop previous turn's ephemeral member cards/segments so a same-named
      // member in the new turn never mixes with prior member paragraphs; keep user/main history.
      return {
        ...base,
        runId: str(d.run_id, base.runId ?? '') || base.runId,
        status: 'running',
        error: null,
        outputSummary: null,
        subagents: {},
        tools: [],
        messages: base.messages.filter((m) => m.role !== 'subagent'),
      };
    case 'run.interrupted':
      return {
        ...base,
        status: 'interrupted',
        interrupts: mergeInterrupts(base.interrupts, d.interrupts),
        subagents: closeRunningSubagents(base.subagents, 'interrupted'),
      };
    case 'run.completed':
      return {
        ...base,
        status: 'succeeded',
        messages: closePartialMessages(base.messages),
        outputSummary: str(d.output_summary_redacted),
        error: null,
        usage: reduceUsage(base.usage, d),
      };
    case 'run.failed':
      return {
        ...base,
        status: 'failed',
        messages: closePartialMessages(base.messages),
        subagents: closeRunningSubagents(base.subagents, 'failed'),
        error: str(d.error, '运行失败'),
      };
    case 'run.cancelled':
      return {
        ...base,
        status: 'cancelled',
        messages: closePartialMessages(base.messages),
        subagents: closeRunningSubagents(base.subagents, 'cancelled'),
        error: null,
      };
    default:
      return base;
  }
}
