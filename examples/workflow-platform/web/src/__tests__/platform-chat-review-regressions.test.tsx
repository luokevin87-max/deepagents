import { describe, expect, it, vi } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { reduceChatEvent, initialChatStreamState } from '../platform/chat/chat-events';
import { useChatStream } from '../platform/chat/use-chat-stream';
import type { ChatStreamState } from '../platform/chat/chat-events';

function sseFrame(seq: number, type: string, data: Record<string, unknown>): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ ...data, type })}\n\n`;
}

describe('ticket 04 review regressions (chat stream)', () => {
  it('start preserves prior turns and appends a user bubble and resets lastSeq so new run events are not dropped', async () => {
    let call = 0;
    const mockFetch = vi.fn(async () => {
      call += 1;
      const body = call === 1
        ? sseFrame(1, 'run.started', { run_id: 'r1', thread_id: 't1', agent_id: 'a', agent_version: 0 })
          + sseFrame(2, 'message.completed', { text: '回复一', role: 'main', agent_name: 'main', message_id: 'm1' })
          + sseFrame(3, 'run.completed', { output_summary_redacted: '回复一', total_tokens: 42, cost_usd: 0.0001, duration_ms: 10 })
        : sseFrame(1, 'run.started', { run_id: 'r2', thread_id: 't1', agent_id: 'a', agent_version: 0 })
          + sseFrame(2, 'message.completed', { text: '回复二', role: 'main', agent_name: 'main', message_id: 'm2' })
          + sseFrame(3, 'run.completed', { output_summary_redacted: '回复二', total_tokens: 99, cost_usd: 0.0002, duration_ms: 12 });
      return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    const { result } = renderHook(() => useChatStream({ authFetch: mockFetch as unknown as typeof fetch, apiBase: 'http://test' }));

    await act(async () => {
      await result.current.start('第一句问题', 'th_test_1', 'req-1');
    });
    expect(result.current.state.status).toBe('succeeded');
    expect(result.current.state.usage?.total_tokens).toBe(42);

    await act(async () => {
      await result.current.start('第二句问题', 'th_test_1', 'req-2');
    });
    const texts = result.current.state.messages.map((m: { text: string }) => m.text);
    expect(texts).toContain('第一句问题');
    expect(texts).toContain('回复一');
    expect(texts).toContain('第二句问题');
    expect(texts).toContain('回复二');
    expect(result.current.state.messages.find((m: { text: string }) => m.text === '第二句问题')?.role).toBe('user');
    expect(result.current.state.usage?.total_tokens).toBe(99);
    expect(result.current.state.runId).toBe('r2');
  });

  it('stream reader stops reading immediately on run.failed and closes partial bubbles', async () => {
    let pullCount = 0;
    const encoder = new TextEncoder();
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        pullCount += 1;
        if (pullCount === 1) {
          controller.enqueue(encoder.encode(
            sseFrame(1, 'message.delta', { text: '半截回复', role: 'main', agent_name: 'main', message_id: 'm9' })
            + sseFrame(2, 'run.failed', { error: '模型连接失败', error_code: 'x' }),
          ));
          return;
        }
        // If implementation keeps reading past terminal frame it would hang here forever.
        return new Promise(() => undefined);
      },
    });
    const mockFetch = vi.fn(async () => new Response(stream, { status: 200 }));
    const { result } = renderHook(() => useChatStream({ authFetch: mockFetch as unknown as typeof fetch, apiBase: 'http://test' }));
    await act(async () => {
      await result.current.start('触发失败', 'th_fail', 'req-f');
    });
    expect(result.current.state.status).toBe('failed');
    expect(result.current.state.error).toContain('模型连接失败');
    expect(result.current.state.messages.find((m: { id: string }) => m.id === 'm9')?.completed).toBe(true);
  });

  it('reducer closes partial assistant bubbles on run.cancelled', () => {
    let s: ChatStreamState = initialChatStreamState();
    s = reduceChatEvent(s, { seq: 1, type: 'message.delta', data: { text: '写到一半', message_id: 'a1', role: 'main', agent_name: 'main' } });
    s = reduceChatEvent(s, { seq: 2, type: 'run.cancelled', data: { reason: '用户主动取消' } });
    expect(s.status).toBe('cancelled');
    expect(s.messages[0].completed).toBe(true);
  });
});
