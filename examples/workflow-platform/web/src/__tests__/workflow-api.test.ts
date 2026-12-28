import { describe, expect, it } from 'vitest';
import { consumeRunSse, startWorkflowRun, validateWorkflowIr } from '../api/workflow-api';
import type { RunEventEnvelope } from '../types/workflow-ir';
import { INVOICE_IR } from '../templates/invoice';

function envelope(seq: number, type: string, data: Record<string, unknown>): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: 'run-1', ts: '2026-12-28T00:00:00Z', type, data })}\n\n`;
}

function fakeFetchResponse(chunks: Uint8Array[], initStatus = 200): Response {
  let index = 0;
  return {
    ok: initStatus >= 200 && initStatus < 300,
    status: initStatus,
    json: async () => ({ detail: 'mock error' }),
    body: {
      getReader() {
        return {
          async read() {
            if (index < chunks.length) {
              return { value: chunks[index++], done: false };
            }
            return { value: undefined, done: true };
          },
        };
      },
    },
  } as unknown as Response;
}

describe('SSE 流与运行 API 客户端', () => {
  it('跨 UTF-8 字节边界分块解析 SSE，跳过 heartbeat 注释帧', async () => {
    const text =
      envelope(1, 'run.started', { title: '发票流程' }) +
      ': heartbeat\n\n' +
      envelope(2, 'node.started', { node_id: 'extract_invoice', title: '发票要素提取' }) +
      envelope(3, 'node.completed', { node_id: 'extract_invoice', output: { invoice_no: '发票-中文' } }) +
      envelope(4, 'run.completed', { output: { summary: '查验完成：通过' } });

    // Encode and split at odd byte offsets to split multi-byte Chinese characters.
    const bytes = new TextEncoder().encode(text);
    const chunks: Uint8Array[] = [];
    for (let offset = 0; offset < bytes.length; offset += 7) {
      chunks.push(bytes.slice(offset, Math.min(offset + 7, bytes.length)));
    }
    const seen: RunEventEnvelope[] = [];
    const mockFetch = (async () => fakeFetchResponse(chunks)) as unknown as typeof fetch;
    const events = await consumeRunSse('http://test', 'run-1', (e) => seen.push(e), {
      fetchImpl: mockFetch,
      lastEventId: 1,
    });
    expect(events.map((e) => e.seq)).toEqual([1, 2, 3, 4]);
    expect(seen).toHaveLength(4);
    expect(events[3].data.output).toEqual({ summary: '查验完成：通过' });
  });

  it('startWorkflowRun 在非 200 时抛出带中文校验信息的错误', async () => {
    const mockFetch = (async () => ({
      ok: false,
      status: 422,
      json: async () => ({
        detail: '工作流定义校验未通过',
        validation_report: {
          valid: false,
          issues: [{ code: 'expression_forbidden', severity: 'error', message_zh: '禁止使用表达式' }],
        },
      }),
    })) as unknown as typeof fetch;

    await expect(
      startWorkflowRun('http://test', 'invoice_minimal', INVOICE_IR, { amount: 1 }, mockFetch),
    ).rejects.toThrow(/禁止使用表达式/);
  });

  it('validateWorkflowIr 正常返回中文报告', async () => {
    const mockFetch = (async () => ({
      ok: true,
      status: 200,
      json: async () => ({ valid: true, issues: [], ir_sha256: 'abc' }),
    })) as unknown as typeof fetch;
    const report = await validateWorkflowIr('http://test', 'invoice_minimal', INVOICE_IR, mockFetch);
    expect(report.valid).toBe(true);
  });
});
