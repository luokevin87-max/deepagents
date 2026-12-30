import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { WorkflowIR } from '../types/workflow-ir';
import { INVOICE_IR } from '../templates/invoice';

interface CapturedRequest {
  method: string;
  url: string;
  body?: Record<string, unknown>;
}

function sseFrame(seq: number, type: string, data: Record<string, unknown>): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: 'run-ui-1', ts: '2026-12-28T00:00:00Z', type, data })}\n\n`;
}

describe('工作台首屏加载、输入映射编辑与试运行蓝→绿', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('加载发票模板、编辑输入映射、节点蓝→绿并展示输出，支持检查流程面板', async () => {
    const requests: CapturedRequest[] = [];
    let releaseFirstRead!: () => void;
    const firstReadGate = new Promise<void>((resolve) => {
      releaseFirstRead = resolve;
    });
    let releaseRemainingRead!: () => void;
    const remainingReadGate = new Promise<void>((resolve) => {
      releaseRemainingRead = resolve;
    });
    let firstStarted = false;
    const encoder = new TextEncoder();

    const initialEvents =
      sseFrame(1, 'run.started', { workflow_id: 'invoice_minimal', title: '发票模板' }) +
      sseFrame(2, 'node.started', { node_id: 'extract_invoice', title: '发票要素提取' });
    const remainingEvents =
      sseFrame(3, 'node.completed', {
        node_id: 'extract_invoice',
        title: '发票要素提取',
        output: { invoice_no: 'INV-2026-001', amount: 888, verified: true },
      }) +
      sseFrame(4, 'node.started', { node_id: 'verify_invoice', title: '发票查验' }) +
      sseFrame(5, 'node.completed', {
        node_id: 'verify_invoice',
        title: '发票查验',
        output: { invoice_no: 'INV-2026-001', verified: true, risk_level: 'low' },
      }) +
      sseFrame(6, 'node.completed', {
        node_id: 'summary',
        title: '结果汇总',
        output: { summary: '汇总完成' },
      }) +
      sseFrame(7, 'node.completed', {
        node_id: 'end',
        title: '结束',
        output: { invoice_no: 'INV-2026-001', amount: 888 },
      }) +
      sseFrame(8, 'run.completed', {
        output: { invoice_no: 'INV-2026-001', amount: 888, summary: '汇总完成，查验通过' },
      });

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
      requests.push({ method, url, body });

      if (method === 'POST' && url.endsWith('/runs')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ run_id: 'run-ui-1', thread_id: 'wf-thread-ui', status: 'pending' }),
        } as unknown as Response;
      }
      if (method === 'POST' && url.endsWith('/validate')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            valid: false,
            issues: [
              {
                code: 'required_input_unbound',
                severity: 'error',
                node_id: 'summary',
                field_path: 'values.amount',
                message_zh: '【发票查验】发票金额必填参数未绑定变量或常量',
                suggestion_zh: '请选择上游金额变量',
              },
            ],
          }),
        } as unknown as Response;
      }
      if (url.endsWith('/stream')) {
        let step = 0;
        const reader = {
          async read(): Promise<{ value: Uint8Array | undefined; done: boolean }> {
            if (step === 0) {
              step = 1;
              firstStarted = true;
              await firstReadGate;
              return { value: encoder.encode(initialEvents), done: false };
            }
            if (step === 1) {
              step = 2;
              await remainingReadGate;
              return { value: encoder.encode(remainingEvents), done: false };
            }
            return { value: undefined, done: true };
          },
        };
        return {
          ok: true,
          status: 200,
          body: { getReader: () => reader },
        } as unknown as Response;
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);

    // 1) First screen renders business Chinese node titles.
    expect(screen.getByTestId('wf.node.title.extract_invoice')).toHaveTextContent('发票要素提取');
    expect(screen.getByTestId('wf.node.title.verify_invoice')).toHaveTextContent('发票查验');
    expect(screen.getByTestId('wf.node.title.summary')).toHaveTextContent('结果汇总');

    // 2) Edit input mapping on verify_invoice.amount: ref -> constant 888.
    fireEvent.change(screen.getByTestId('wf.mapping.mode.verify_invoice.amount'), {
      target: { value: 'constant' },
    });
    fireEvent.change(screen.getByTestId('wf.mapping.value.verify_invoice.amount'), {
      target: { value: '888' },
    });

    // 3) Click 检查流程 and inspect Chinese report + click-to-select issue node.
    fireEvent.click(screen.getByTestId('wf.validate.button'));
    await waitFor(() =>
      expect(screen.getByTestId('wf.validation.panel')).toHaveTextContent('发票金额必填参数未绑定变量或常量'),
    );

    // Click validation issue selects its target node in inspector (was verify_invoice).
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('verify_invoice');
    fireEvent.click(screen.getByTestId('wf.validation.issue.0'));
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('summary');

    // 4) Click 试运行.
    fireEvent.click(screen.getByTestId('wf.run.button'));

    // Stream first read is gated; release it and assert blue running state before completion arrives.
    await waitFor(() => expect(firstStarted).toBe(true));
    await act(async () => {
      releaseFirstRead();
    });

    await waitFor(() => {
      expect(screen.getByTestId('wf.node.card.extract_invoice')).toHaveAttribute('data-status', 'running');
    });
    expect(screen.getByTestId('wf.node.card.extract_invoice')).toHaveClass('wf-node-card--running');

    // Release remaining chunks to complete the run -> all nodes green with outputs.
    await act(async () => {
      releaseRemainingRead();
    });
    await waitFor(() => {
      expect(screen.getByTestId('wf.run.status')).toHaveTextContent('已完成');
    });
    expect(screen.getByTestId('wf.node.card.extract_invoice')).toHaveAttribute('data-status', 'succeeded');
    expect(screen.getByTestId('wf.node.card.extract_invoice')).toHaveClass('wf-node-card--succeeded');
    expect(screen.getByTestId('wf.node.card.verify_invoice')).toHaveClass('wf-node-card--succeeded');
    expect(screen.getByTestId('wf.node.card.summary')).toHaveClass('wf-node-card--succeeded');
    expect(screen.getByTestId('wf.node.card.end')).toHaveClass('wf-node-card--succeeded');
    expect(screen.getByTestId('wf.node.output.extract_invoice')).toHaveTextContent('INV-2026-001');
    expect(screen.getByTestId('wf.run.output')).toHaveTextContent('查验通过');

    // Verify submitted IR carried the edited mapping and run input values.
    const runPost = requests.find((r) => r.method === 'POST' && r.url.endsWith('/runs'));
    expect(runPost).toBeDefined();
    const submittedIr = runPost?.body?.ir as WorkflowIR;
    const verifyNode = submittedIr.nodes.find((n) => n.id === 'verify_invoice');
    expect((verifyNode?.config.inputs as Record<string, unknown>).amount).toEqual({
      type: 'constant',
      content: 888,
    });
    expect(runPost?.body?.input).toMatchObject({ invoice_no: 'INV-2026-001', amount: 1280 });

    expect(INVOICE_IR.workflow_id).toBe('invoice_minimal');
  });
});
