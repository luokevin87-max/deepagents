import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { WorkflowIR } from '../types/workflow-ir';

function sseFrame(seq: number, type: string, data: Record<string, unknown>): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: 'run-par-ui', ts: '2026-12-29T00:00:00Z', type, data })}\n\n`;
}

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as unknown as Response;
}

function finiteStreamResponse(frames: string): Response {
  const bytes = new TextEncoder().encode(frames);
  let sent = false;
  return {
    ok: true,
    status: 200,
    body: {
      getReader: () => ({
        async read() {
          if (!sent) {
            sent = true;
            return { value: bytes, done: false };
          }
          return { value: undefined, done: true };
        },
      }),
    },
  } as unknown as Response;
}

describe('票 15：App 并行模板渲染、分支实时状态、SSE 自动重连与取消按钮', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('加载并行模板渲染并行节点与端口，变量选择器符合 B3 作用域，支持添加并行节点按钮', async () => {
    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      throw new Error(`unexpected fetch: ${String(input)}`);
    });
    vi.stubGlobal('fetch', mockFetch);
    render(<App initialDemoPresets />);

    fireEvent.click(screen.getByTestId('wf.parallel.template-button'));
    expect(screen.getByTestId('wf.template.select')).toHaveValue('invoice_parallel');
    expect(screen.getByTestId('wf.node.title.reviews_fork')).toHaveTextContent('并行审核开始');
    expect(screen.getByTestId('wf.node.title.reviews_join')).toHaveTextContent('并行审核汇合');
    expect(screen.getByTestId('wf.node.title.tax_review')).toHaveTextContent('税务真伪查验');
    expect(screen.getByTestId('wf.node.title.budget_review')).toHaveTextContent('预算额度核对');
    expect(document.querySelector('[data-port-entity-id="port_output_reviews_fork_branch_1"]')).not.toBeNull();
    expect(document.querySelector('[data-port-entity-id="port_input_reviews_join_in_2"]')).not.toBeNull();

    // 分支内 tax_review 变量选择器排除兄弟 budget_review，保留 extract_invoice/start
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'tax_review' } });
    const branchSelect = screen.getByTestId('wf.mapping.value.tax_review.invoice_no') as HTMLSelectElement;
    const branchOptionValues = Array.from(branchSelect.options).map((o) => o.value);
    expect(branchOptionValues.some((v) => v.includes('budget_review'))).toBe(false);
    expect(branchOptionValues.some((v) => v.includes('extract_invoice'))).toBe(true);

    // 汇合后 summary 变量选择器包含两个分支节点字段
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'summary' } });
    const summarySelect = screen.getByTestId('wf.mapping.value.summary.verified') as HTMLSelectElement;
    const summaryOptionValues = Array.from(summarySelect.options).map((o) => o.value);
    expect(summaryOptionValues).toContain(JSON.stringify(['tax_review', 'verified']));
    expect(summaryOptionValues.some((v) => v.includes('budget_review'))).toBe(true);

    // 添加并行开始 / 并行汇合按钮把节点插入画布并展示中文提示
    fireEvent.click(screen.getByTestId('wf.parallel.add-fork'));
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('parallel_fork_2');
    expect(screen.getByTestId('wf.parallel.hint')).toHaveTextContent('并行开始');
    fireEvent.click(screen.getByTestId('wf.parallel.add-join'));
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('parallel_join_2');
    expect(screen.getByTestId('wf.node.card.parallel_join_2')).toBeInTheDocument();
  });

  it('并行分支节点独立蓝→绿更新，SSE 意外断开后自动带 Last-Event-ID 重连且不重复处理重叠事件', async () => {
    const streamRequests: Array<{ url: string; headers: Record<string, string> }> = [];
    const postIrBodies: WorkflowIR[] = [];

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (method === 'POST' && url.endsWith('/runs')) {
        postIrBodies.push(JSON.parse(String(init?.body)).ir as WorkflowIR);
        return jsonResponse({ run_id: 'run-par-ui', thread_id: 't-par', status: 'pending' });
      }
      if (url.endsWith('/stream')) {
        streamRequests.push({ url, headers: (init?.headers ?? {}) as Record<string, string> });
        if (streamRequests.length === 1) {
          // Stream closes early without terminal event after 4 business events.
          return finiteStreamResponse(
            sseFrame(1, 'run.started', { workflow_id: 'invoice_parallel' }) +
              sseFrame(2, 'node.started', { node_id: 'tax_review', title: '税务真伪查验' }) +
              sseFrame(3, 'node.started', { node_id: 'budget_review', title: '预算额度核对' }) +
              sseFrame(4, 'node.completed', { node_id: 'tax_review', title: '税务真伪查验', output: { verified: true } }),
          );
        }
        return finiteStreamResponse(
          sseFrame(4, 'node.completed', { node_id: 'tax_review', output: { verified: true } }) +
            sseFrame(5, 'node.completed', { node_id: 'budget_review', title: '预算额度核对', output: { budget_ok: true } }) +
            sseFrame(6, 'node.completed', { node_id: 'reviews_join', title: '并行审核汇合', output: {} }) +
            sseFrame(7, 'run.completed', { output: { verified: true, budget_ok: true } }),
        );
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);
    render(<App initialDemoPresets />);

    fireEvent.change(screen.getByTestId('wf.template.select'), { target: { value: 'invoice_parallel' } });
    fireEvent.click(screen.getByTestId('wf.run.button'));

    // Branch A green while Branch B still blue/running, join not run yet (after first reconnect replay dedupe).
    await waitFor(() => {
      expect(streamRequests.length).toBe(2);
    });
    expect(streamRequests[1].headers['Last-Event-ID']).toBe('4');

    // Stream 1 closed early, App auto-reconnected with Last-Event-ID=4 and replayed through run.completed.
    await waitFor(() => {
      expect(screen.getByTestId('wf.run.status')).toHaveTextContent('已完成');
    });
    expect(screen.getByTestId('wf.node.card.tax_review')).toHaveAttribute('data-status', 'succeeded');
    expect(screen.getByTestId('wf.node.card.budget_review')).toHaveAttribute('data-status', 'succeeded');
    expect(screen.getByTestId('wf.node.card.reviews_join')).toHaveAttribute('data-status', 'succeeded');
    expect(screen.getByTestId('wf.cancel.button')).toBeDisabled();
    expect(postIrBodies[0]?.nodes.some((n) => n.type === 'parallel_fork' && n.id === 'reviews_fork')).toBe(true);

  });

  it('先验证中间态分支独立高亮（分支A绿、分支B蓝、汇合未运行）', async () => {
    let releaseRest!: () => void;
    const restGate = new Promise<void>((resolve) => {
      releaseRest = resolve;
    });
    const encoder = new TextEncoder();
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (method === 'POST' && url.endsWith('/runs')) {
        return jsonResponse({ run_id: 'run-par-mid', thread_id: 't', status: 'pending' });
      }
      if (url.endsWith('/stream')) {
        let step = 0;
        return {
          ok: true,
          status: 200,
          body: {
            getReader: () => ({
              async read() {
                if (step === 0) {
                  step = 1;
                  return {
                    value: encoder.encode(
                      sseFrame(1, 'run.started', {}) +
                        sseFrame(2, 'node.started', { node_id: 'tax_review' }) +
                        sseFrame(3, 'node.started', { node_id: 'budget_review' }) +
                        sseFrame(4, 'node.completed', { node_id: 'tax_review', output: { verified: true } }),
                    ),
                    done: false,
                  };
                }
                if (step === 1) {
                  step = 2;
                  await restGate;
                  return {
                    value: encoder.encode(
                      sseFrame(5, 'node.completed', { node_id: 'budget_review', output: { budget_ok: true } }) +
                        sseFrame(6, 'node.completed', { node_id: 'reviews_join', output: {} }) +
                        sseFrame(7, 'run.completed', { output: {} }),
                    ),
                    done: false,
                  };
                }
                return { value: undefined, done: true };
              },
            }),
          },
        } as unknown as Response;
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);
    render(<App initialDemoPresets />);
    fireEvent.change(screen.getByTestId('wf.template.select'), { target: { value: 'invoice_parallel' } });
    await act(async () => {
      fireEvent.click(screen.getByTestId('wf.run.button'));
    });

    await waitFor(() => {
      expect(screen.getByTestId('wf.node.card.tax_review')).toHaveAttribute('data-status', 'succeeded');
    });
    expect(screen.getByTestId('wf.node.card.budget_review')).toHaveAttribute('data-status', 'running');
    expect(screen.getByTestId('wf.node.card.budget_review')).toHaveClass('wf-node-card--running');
    expect(screen.getByTestId('wf.node.card.reviews_join')).toHaveAttribute('data-status', 'idle');

    await act(async () => {
      releaseRest();
    });
    await waitFor(() => {
      expect(screen.getByTestId('wf.run.status')).toHaveTextContent('已完成');
    });
  });

  it('点击取消按钮调用 /cancel API，更新为已取消并干净停止 SSE 循环', async () => {
    const cancelUrls: string[] = [];
    let abortObserved = false;
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (method === 'POST' && url.endsWith('/runs')) {
        return jsonResponse({ run_id: 'run-cancel-ui', thread_id: 't-cancel', status: 'pending' });
      }
      if (method === 'POST' && url.endsWith('/cancel')) {
        cancelUrls.push(url);
        return jsonResponse({ run_id: 'run-cancel-ui', status: 'cancelled', cancelled_interrupts: 0 });
      }
      if (url.endsWith('/stream')) {
        const signal = init?.signal;
        const bytes = new TextEncoder().encode(
          sseFrame(1, 'run.started', {}) + sseFrame(2, 'node.started', { node_id: 'tax_review', title: '税务真伪查验' }),
        );
        let step = 0;
        return {
          ok: true,
          status: 200,
          body: {
            getReader: () => ({
              async read() {
                if (step === 0) {
                  step = 1;
                  return { value: bytes, done: false };
                }
                return new Promise((resolve) => {
                  if (signal?.aborted) {
                    resolve({ value: undefined, done: true });
                    return;
                  }
                  signal?.addEventListener(
                    'abort',
                    () => {
                      abortObserved = true;
                      resolve({ value: undefined, done: true });
                    },
                    { once: true },
                  );
                });
              },
            }),
          },
        } as unknown as Response;
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);
    render(<App initialDemoPresets />);
    fireEvent.change(screen.getByTestId('wf.template.select'), { target: { value: 'invoice_parallel' } });

    const cancelBtn = screen.getByTestId('wf.cancel.button') as HTMLButtonElement;
    expect(cancelBtn.disabled).toBe(true);

    await act(async () => {
      fireEvent.click(screen.getByTestId('wf.run.button'));
    });
    await waitFor(() => {
      expect(screen.getByTestId('wf.node.card.tax_review')).toHaveAttribute('data-status', 'running');
    });
    expect(cancelBtn.disabled).toBe(false);

    await act(async () => {
      fireEvent.click(cancelBtn);
    });
    await waitFor(() => {
      expect(screen.getByTestId('wf.run.status')).toHaveTextContent('已取消');
    });
    expect(cancelUrls).toHaveLength(1);
    expect(cancelUrls[0]).toContain('/api/v1/runs/run-cancel-ui/cancel');
    expect(cancelBtn.disabled).toBe(true);
    expect(screen.getByTestId('wf.node.card.tax_review')).toHaveAttribute('data-status', 'cancelled');
    expect(screen.queryByTestId('wf.run.error')).toBeNull();
    await waitFor(() => expect(abortObserved).toBe(true));
  });
});
