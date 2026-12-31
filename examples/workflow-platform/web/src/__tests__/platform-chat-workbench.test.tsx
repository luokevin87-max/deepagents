import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatWorkbenchPage } from '../platform/chat/chat-workbench-page';
import { MessageList } from '../platform/chat/message-list';
import { MemoryInspectorPanel } from '../platform/chat/memory-inspector-panel';
import { AgentForm } from '../platform/agents/agent-form';
import type { MemoryUsageData } from '../platform/types';

interface MockStreamHandle {
  controller: ReadableStreamDefaultController<Uint8Array>;
  signal: AbortSignal | undefined;
}

function sseFrame(id: number, event: string, data: Record<string, unknown>): string {
  return `id: ${id}\nevent: ${event}\ndata: ${JSON.stringify({ run_id: 'run-1', ...data })}\n\n`;
}

function setupWorkbenchMock(options: { autoComplete?: boolean } = {}) {
  const encoder = new TextEncoder();
  const streams: MockStreamHandle[] = [];
  const cancelCalls: Array<{ url: string; method: string }> = [];

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    const method = (init?.method ?? 'GET').toUpperCase();
    const path = new URL(url).pathname;
    const reply = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

    if (path === '/api/v1/me') {
      return reply({ user_id: 'local-user', roles: ['local'], permissions: ['edit', 'publish', 'run', 'approve'] });
    }
    if (path === '/api/v1/agents' && method === 'GET') {
      return reply({ agents: [{ agent_id: 'agent_a', title: '智能体A', status: 'draft', latest_version: 2 }] });
    }
    if (path === '/api/v1/agent-runtime/models') {
      return reply({
        models: [
          { id: 'offline-demo', label: '内置离线演示模型（offline-demo）', kind: 'offline', badge: '内置离线演示模型' },
          { id: 'gw-model', label: 'gw-model（已连接网关）', kind: 'gateway', badge: '已连接网关' },
        ],
        gateway_configured: false,
        default_model: 'offline-demo',
        gateway_label: '内置离线演示模型',
      });
    }
    if (path === '/api/v1/agent-runtime/model-gateway/status') {
      return reply({ configured: false, mode: 'offline-demo', label: '内置离线演示模型', default_model: 'offline-demo' });
    }
    if (path === '/api/v1/agent-runtime/threads' && method === 'GET') {
      return reply({ threads: [{ thread_id: 'th_1', agent_id: 'agent_a', agent_version: 0, title: '会话一', status: 'active' }] });
    }
    if (path === '/api/v1/agent-runtime/threads' && method === 'POST') {
      return reply({ thread_id: 'th_1', agent_id: 'agent_a', agent_version: 0, title: '会话一', status: 'active' });
    }
    if (path.endsWith('/state')) {
      return reply({ thread_id: 'th_1', messages: [], todos: [], interrupts: [] });
    }
    if (path.endsWith('/active-run')) {
      return reply({ active_run: null });
    }
    if (path.endsWith('/runs/stream')) {
      const signal = init?.signal ?? undefined;
      let ctrl!: ReadableStreamDefaultController<Uint8Array>;
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          ctrl = controller;
          controller.enqueue(encoder.encode(sseFrame(1, 'run.started', { run_id: 'run-1', thread_id: 'th_1' })));
          if (options.autoComplete) {
            controller.enqueue(encoder.encode(sseFrame(2, 'run.completed', { output_summary_redacted: '完成', total_tokens: 10, cost_usd: 0 })));
            controller.close();
          }
        },
      });
      streams.push({ get controller() { return ctrl; }, signal });
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    }
    if (path.endsWith('/cancel')) {
      cancelCalls.push({ url: path, method });
      return reply({ run_id: 'run-1', status: 'cancelled', idempotent: false });
    }
    return reply({});
  });

  return { fetchMock: fetchMock as unknown as typeof fetch, streams, cancelCalls };
}

describe('platform chat workbench interactions and security', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })));
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('unmount detaches local AbortController without calling cancel API', async () => {
    const mock = setupWorkbenchMock();
    const { unmount } = render(<ChatWorkbenchPage authFetch={mock.fetchMock} apiBase="http://api.test" />);
    await screen.findByTestId('pa.chat.thread.th_1');
    fireEvent.change(screen.getByTestId('pa.chat.input'), { target: { value: '你好' } });
    fireEvent.click(screen.getByTestId('pa.chat.send'));

    await waitFor(() => expect(mock.streams).toHaveLength(1));
    expect(screen.getByTestId('pa.chat.status').textContent).toContain('运行中');
    expect(mock.cancelCalls).toHaveLength(0);

    unmount();
    expect(mock.streams[0].signal?.aborted).toBe(true);
    expect(mock.cancelCalls).toHaveLength(0);
  });

  it('switching threads aborts only local stream without cancel API', async () => {
    const mock = setupWorkbenchMock();
    render(<ChatWorkbenchPage authFetch={mock.fetchMock} apiBase="http://api.test" />);
    await screen.findByTestId('pa.chat.thread.th_1');
    fireEvent.change(screen.getByTestId('pa.chat.input'), { target: { value: '慢速' } });
    fireEvent.click(screen.getByTestId('pa.chat.send'));
    await waitFor(() => expect(mock.streams).toHaveLength(1));
    fireEvent.click(screen.getByTestId('pa.chat.new-thread'));
    await waitFor(() => expect(mock.streams[0].signal?.aborted).toBe(true));
    expect(mock.cancelCalls).toHaveLength(0);
  });

  it('clicking stop calls run cancel API once and reflects cancelled event', async () => {
    const mock = setupWorkbenchMock();
    render(<ChatWorkbenchPage authFetch={mock.fetchMock} apiBase="http://api.test" />);
    await screen.findByTestId('pa.chat.thread.th_1');
    fireEvent.change(screen.getByTestId('pa.chat.input'), { target: { value: '慢速' } });
    fireEvent.click(screen.getByTestId('pa.chat.send'));
    await waitFor(() => expect(screen.getByTestId('pa.chat.status').textContent).toContain('运行中'));

    fireEvent.click(screen.getByTestId('pa.chat.stop'));
    await waitFor(() => expect(mock.cancelCalls).toHaveLength(1));
    expect(mock.cancelCalls[0].url).toBe('/api/v1/agent-runtime/runs/run-1/cancel');
    expect(mock.cancelCalls[0].method).toBe('POST');

    mock.streams[0].controller.enqueue(new TextEncoder().encode(sseFrame(2, 'run.cancelled', { reason: '用户主动取消' })));
    mock.streams[0].controller.close();
    await waitFor(() => expect(screen.getByTestId('pa.chat.status').textContent).toContain('已取消'));
  });

  it('renders inspector partitions separately without cross-contamination', () => {
    const usage: MemoryUsageData = {
      loaded_skills: ['finance-skill'],
      injected_bytes: 256,
      read_memory_paths: ['/memories/AGENTS.md'],
      total_tokens: 120,
      cost_usd: 0.00024,
    };
    render(<MemoryInspectorPanel usage={usage} />);
    const loaded = screen.getByTestId('pa.inspector.loaded-skills');
    const read = screen.getByTestId('pa.inspector.read-memory');
    expect(within(loaded).getByText('finance-skill')).toBeTruthy();
    expect(within(loaded).queryByText('/memories/AGENTS.md')).toBeNull();
    expect(within(read).getByText('/memories/AGENTS.md')).toBeTruthy();
    expect(within(read).queryByText('finance-skill')).toBeNull();
    expect(screen.getByTestId('pa.inspector.tokens').textContent).toBe('120');
  });

  it('renders XSS-like model output strictly as text nodes', () => {
    const payload = '<img src=x onerror=alert(1)><script>alert(2)</script>';
    const { container } = render(
      <MessageList messages={[{ id: 'xss', role: 'main', text: payload, agentName: 'main', completed: true }]} />,
    );
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect(container.textContent).toContain(payload);
  });

  it('model form dropdown updates model input while keeping manual input editable', async () => {
    const mock = setupWorkbenchMock();
    render(
      <AgentForm
        mode="create"
        initialSpec={{ agent_id: '', title: '', model: 'offline-demo', system_prompt: '' }}
        onSave={async () => null}
        authFetch={mock.fetchMock}
        bindingsVisible={false}
      />,
    );
    const select = (await screen.findByTestId('pa.agent.model.select')) as HTMLSelectElement;
    await waitFor(() => expect(within(select).getAllByRole('option').length).toBeGreaterThanOrEqual(3));
    fireEvent.change(select, { target: { value: 'gw-model' } });
    expect((screen.getByTestId('pa.agent.field.model') as HTMLInputElement).value).toBe('gw-model');
    fireEvent.change(screen.getByTestId('pa.agent.field.model'), { target: { value: 'manual-model-x' } });
    expect((screen.getByTestId('pa.agent.field.model') as HTMLInputElement).value).toBe('manual-model-x');
  });
});
