import { platformRequest } from '../api-client';

const MEMORY_PREFIX = '/api/v1/agent-memory';

export interface MemorySessionSummary {
  thread_id: string;
  agent_id?: string;
  scene_id?: string;
  title?: string;
  user_id?: string;
  agent_version?: number;
  status?: string;
  updated_at?: string;
}

export interface MemoryOverview {
  sessions?: MemorySessionSummary[];
  user_ids?: string[];
  users?: string[];
  scene_ids?: string[];
  scenes?: string[];
}

export interface SessionToolCall {
  name: string;
  id: string;
  args?: Record<string, unknown>;
}

export interface SessionMessage {
  id: string;
  role: string;
  content: string;
  tool_calls?: SessionToolCall[];
}

export interface SessionTodo {
  content: string;
  status: string;
  id?: string;
}

export interface SessionInterrupt {
  id: string;
  action_names?: string[];
  action_summaries?: string[];
  review_configs?: Array<Record<string, unknown>>;
}

export interface SessionMemoryDetail {
  thread_id: string;
  title?: string;
  agent_id?: string;
  scene_id?: string;
  user_id?: string;
  messages?: SessionMessage[];
  todos?: SessionTodo[];
  interrupts?: SessionInterrupt[];
  summary?: string;
}

export interface UserMemoryFile {
  path: string;
  key?: string;
  content: string;
  lines: number;
  chars: number;
}

export interface UserMemoryDetail {
  user_id: string;
  files?: UserMemoryFile[];
  count?: number;
}

export interface SceneEntry {
  memory_id: string;
  content: string;
  status: string;
  runs?: unknown[];
  revision_history?: unknown[];
  suspect_reason?: string | null;
  [key: string]: unknown;
}

export interface SceneRun {
  run_id?: string;
  id?: string;
  outcome?: string;
  created_at?: string;
  finished_at?: string;
  [key: string]: unknown;
}

export interface SceneMemoryDetail {
  scene_id: string;
  playbook_markdown?: string;
  playbook?: Record<string, unknown> | null;
  memory_index_markdown?: string;
  entries?: SceneEntry[];
  runs?: SceneRun[];
  inbox?: Array<Record<string, unknown>>;
  inbox_stats?: Record<string, unknown>;
  entry_stats?: Array<Record<string, unknown>>;
  pending_review?: SceneEntry[];
  injection?: {
    index_bytes?: number;
    playbook_bytes?: number;
    budget_bytes?: number;
  };
}

export interface RunReplayData {
  plan?: unknown[];
  todos?: unknown[];
  tool_calls?: unknown[];
  outcome?: string;
  case?: Record<string, unknown>;
  [key: string]: unknown;
}

function seg(value: string): string {
  return encodeURIComponent(value);
}

export function fetchMemoryOverview(apiBase: string, authFetch?: typeof fetch): Promise<MemoryOverview> {
  return platformRequest<MemoryOverview>(apiBase, `${MEMORY_PREFIX}/overview`, {}, authFetch);
}

export function fetchSessionMemory(apiBase: string, threadId: string, authFetch?: typeof fetch): Promise<SessionMemoryDetail> {
  return platformRequest<SessionMemoryDetail>(apiBase, `${MEMORY_PREFIX}/sessions/${seg(threadId)}`, {}, authFetch);
}

export function fetchUserMemory(apiBase: string, userId: string, authFetch?: typeof fetch): Promise<UserMemoryDetail> {
  return platformRequest<UserMemoryDetail>(apiBase, `${MEMORY_PREFIX}/users/${seg(userId)}`, {}, authFetch);
}

export function fetchSceneMemory(apiBase: string, sceneId: string, authFetch?: typeof fetch): Promise<SceneMemoryDetail> {
  return platformRequest<SceneMemoryDetail>(apiBase, `${MEMORY_PREFIX}/scenes/${seg(sceneId)}`, {}, authFetch);
}

export function reviseSceneEntry(
  apiBase: string,
  sceneId: string,
  memoryId: string,
  body: { content: string; reason: string },
  authFetch?: typeof fetch,
): Promise<unknown> {
  return platformRequest(apiBase, `${MEMORY_PREFIX}/scenes/${seg(sceneId)}/entries/${seg(memoryId)}/revise`, {
    method: 'POST',
    body,
  }, authFetch);
}

export function suspectSceneEntry(
  apiBase: string,
  sceneId: string,
  memoryId: string,
  body: { reason: string },
  authFetch?: typeof fetch,
): Promise<unknown> {
  return platformRequest(apiBase, `${MEMORY_PREFIX}/scenes/${seg(sceneId)}/entries/${seg(memoryId)}/suspect`, {
    method: 'POST',
    body,
  }, authFetch);
}

export function consolidateScene(
  apiBase: string,
  sceneId: string,
  mode: 'light' | 'heavy',
  authFetch?: typeof fetch,
): Promise<{ mode?: string; result?: Record<string, unknown>; [key: string]: unknown }> {
  return platformRequest(apiBase, `${MEMORY_PREFIX}/scenes/${seg(sceneId)}/consolidate`, {
    method: 'POST',
    body: { mode },
  }, authFetch);
}

export function fetchSceneRunReplay(
  apiBase: string,
  sceneId: string,
  runId: string,
  authFetch?: typeof fetch,
): Promise<RunReplayData> {
  return platformRequest<RunReplayData>(apiBase, `/api/v1/scenes/${seg(sceneId)}/runs/${seg(runId)}/replay`, {}, authFetch);
}
