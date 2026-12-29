import { describe, expect, it, vi } from 'vitest';
import { cancelWorkflowRun, consumeRunSseWithReconnect } from '../api/workflow-api';
import type { RunEventEnvelope } from '../types/workflow-ir';

function frame(seq: number, type: string, data: Record<string, unknown> = {}): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: 'run-sse', ts: '2026-12-29T00:00:00Z', type, data })}\n\n`;
}

function streamResponse(chunks: Array<Uint8Array | string>, errorAfter?: Error): Response {
  const encoder = new TextEncoder();
  const encoded = chunks.map((c) => (typeof c === 'string' ? encoder.encode(c) : c));
  let idx = 0;
  return {
    ok: true,
    status: 200,
    body: {
      getReader() {
        return {
          async read(): Promise<{ value: Uint8Array | undefined; done: boolean }> {
            if (idx < encoded.length) {
              return { value: encoded[idx++], done: false };
            }
            if (errorAfter) {
              throw errorAfter;
            }
            return { value: undefined, done: true };
          },
        };
      },
    },
  } as unknown as Response;
}

describe('SSE 断线自动重连与去重客户端', () => {
  it('部分字节分块、heartbeat 注释帧后断连，携带 Last-Event-ID 重连并跳过重叠 replay 事件', async () => {
    const firstText =
      ': heartbeat\n\n' +
      frame(1, 'run.started', { title: '中文标题' }) +
      frame(2, 'node.started', { node_id: 'b1' }) +
      frame(3, 'node.completed', { node_id: 'b1', output: { msg: '中文分支完成' } });
    const bytes = new TextEncoder().encode(firstText);
    // Split inside Chinese multi-byte chars at last 5 bytes to simulate partial network chunk.
    const firstChunks = [bytes.slice(0, bytes.length - 5), bytes.slice(bytes.length - 5)];

    const secondText =
      ': heartbeat\n\n' +
      frame(3, 'node.completed', { node_id: 'b1', output: { msg: '中文分支完成' } }) + // overlapping replay seq=3
      frame(2, 'node.started', { node_id: 'b1' }) + // stale replay seq=2
      frame(4, 'node.completed', { node_id: 'b2', output: { tag: 'b' } }) +
      frame(5, 'run.completed', { output: { ok: true } });

    const calls: Array<{ url: string; headers: Record<string, string> }> = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      calls.push({ url: String(input), headers });
      if (calls.length === 1) {
        return streamResponse(firstChunks);
      }
      return streamResponse([secondText]);
    }) as unknown as typeof fetch;

    const seen: RunEventEnvelope[] = [];
    const delivered = await consumeRunSseWithReconnect('http://test/', 'run-sse', (e) => seen.push(e), {
      fetchImpl: mockFetch,
      reconnectDelayMs: 5,
      maxReconnectAttempts: 3,
    });

    expect(calls).toHaveLength(2);
    expect(calls[0].headers['Last-Event-ID']).toBeUndefined();
    expect(calls[1].url).toContain('/api/v1/runs/run-sse/stream');
    expect(calls[1].headers['Last-Event-ID']).toBe('3');
    expect(seen.map((e) => e.seq)).toEqual([1, 2, 3, 4, 5]);
    expect(delivered.map((e) => e.seq)).toEqual([1, 2, 3, 4, 5]);
    expect(seen[2].data).toMatchObject({ node_id: 'b1', output: { msg: '中文分支完成' } });
  });

  it('reader.read() 抛出网络异常后自动重连，终态事件后停止不再重连', async () => {
    const mockFetch = vi
      .fn()
      .mockImplementationOnce(async () =>
        streamResponse([frame(1, 'run.started')], new Error('network connection reset')),
      )
      .mockImplementationOnce(async () =>
        streamResponse([
          frame(1, 'run.started'),
          frame(2, 'run.cancelled', { reason: '用户取消' }),
          frame(3, 'node.completed'),
        ]),
      ) as unknown as typeof fetch;

    const seen: number[] = [];
    const reconnects: Array<[number, number]> = [];
    await consumeRunSseWithReconnect('http://test', 'run-sse', (e) => seen.push(e.seq), {
      fetchImpl: mockFetch,
      reconnectDelayMs: 1,
      maxReconnectAttempts: 3,
      onReconnect: (attempt, lastSeq) => reconnects.push([attempt, lastSeq]),
    });

    expect(mockFetch).toHaveBeenCalledTimes(2);
    expect(reconnects).toEqual([[1, 1]]);
    expect(seen).toEqual([1, 2]); // seq 3 after run.cancelled not duplicated, and no 3rd connection
  });

  it('AbortController 中止退避 sleep 后立即结束，不再发起新的 SSE 请求', async () => {
    const controller = new AbortController();
    const mockFetch = vi.fn(async () => streamResponse([frame(1, 'run.started')])) as unknown as typeof fetch;

    const promise = consumeRunSseWithReconnect('http://test', 'run-sse', () => {}, {
      fetchImpl: mockFetch,
      signal: controller.signal,
      reconnectDelayMs: 60000,
      maxReconnectAttempts: 5,
      onReconnect: () => {
        controller.abort();
      },
    });

    await promise;
    expect(mockFetch).toHaveBeenCalledTimes(1);
  });

  it('shouldReconnect 返回 false（例如等待审批中）时流关闭不自动重连', async () => {
    const mockFetch = vi.fn(async () => streamResponse([frame(8, 'interrupt', { interrupt_id: 'i1' })])) as unknown as typeof fetch;
    await consumeRunSseWithReconnect('http://test', 'run-sse', () => {}, {
      fetchImpl: mockFetch,
      reconnectDelayMs: 1,
      shouldReconnect: () => false,
    });
    expect(mockFetch).toHaveBeenCalledTimes(1);
  });

  it('cancelWorkflowRun 调用正确端点并在 409 时抛出后端中文原因', async () => {
    const okFetch = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ run_id: 'run-9', status: 'cancelled' }),
    })) as unknown as typeof fetch;
    const res = await cancelWorkflowRun('http://test/', 'run-9', okFetch);
    expect(res.status).toBe('cancelled');
    expect(okFetch).toHaveBeenCalledWith(
      'http://test/api/v1/runs/run-9/cancel',
      expect.objectContaining({ method: 'POST' }),
    );

    const conflictFetch = vi.fn(async () => ({
      ok: false,
      status: 409,
      json: async () => ({ detail: '运行记录当前状态为 succeeded, 已进入终态不能取消' }),
    })) as unknown as typeof fetch;
    await expect(cancelWorkflowRun('http://test', 'run-9', conflictFetch)).rejects.toThrow(/已进入终态不能取消/);
  });
});
