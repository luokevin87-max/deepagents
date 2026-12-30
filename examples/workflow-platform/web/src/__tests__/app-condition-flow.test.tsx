import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { WorkflowIR } from '../types/workflow-ir';

function sseFrame(seq: number, type: string, data: Record<string, unknown>): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: 'run-cond-ui', ts: '2026-12-28T00:00:00Z', type, data })}\n\n`;
}

function mockSseStream(frames: string) {
  const encoder = new TextEncoder();
  let sent = false;
  return {
    ok: true,
    status: 200,
    body: {
      getReader: () => ({
        async read(): Promise<{ value: Uint8Array | undefined; done: boolean }> {
          if (!sent) {
            sent = true;
            return { value: encoder.encode(frames), done: false };
          }
          return { value: undefined, done: true };
        },
      }),
    },
  } as unknown as Response;
}

describe('票 13：App 条件分支编辑、支配作用域选择器、试运行路径高亮与校验定位', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('大额试运行只高亮实际走到路径，右侧编辑阈值同步进提交 IR', async () => {
    const submittedBodies: Record<string, unknown>[] = [];
    const frames =
      sseFrame(1, 'run.started', { workflow_id: 'invoice_condition' }) +
      sseFrame(2, 'node.started', { node_id: 'start', title: '开始' }) +
      sseFrame(3, 'node.completed', { node_id: 'start', title: '开始', output: { amount: 60000 } }) +
      sseFrame(4, 'node.started', { node_id: 'extract_invoice', title: '发票要素提取' }) +
      sseFrame(5, 'node.completed', { node_id: 'extract_invoice', title: '发票要素提取', output: { amount: 60000 } }) +
      sseFrame(6, 'node.completed', { node_id: 'verify_invoice', title: '发票查验', output: { verified: true } }) +
      sseFrame(7, 'node.completed', { node_id: 'amount_check', title: '金额分级', output: { branch: 'high' } }) +
      sseFrame(8, 'node.completed', { node_id: 'high_summary', title: '大额复核汇总', output: { risk_level: 'high' } }) +
      sseFrame(9, 'node.completed', { node_id: 'end', title: '结束', output: { branch: 'high' } }) +
      sseFrame(10, 'run.completed', { output: { branch: 'high', amount: 60000 } });

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'POST' && url.endsWith('/runs')) {
        submittedBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        return {
          ok: true,
          status: 200,
          json: async () => ({ run_id: 'run-cond-ui', thread_id: 't-cond', status: 'pending' }),
        } as unknown as Response;
      }
      if (url.endsWith('/stream')) {
        return mockSseStream(frames);
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);
    expect(screen.getByTestId('wf.template.select')).toHaveValue('invoice_condition');
    expect(screen.getByTestId('wf.node.title.amount_check')).toHaveTextContent('金额分级');

    // 默认金额 1280，改为 60000，并在右侧面板编辑条件阈值
    fireEvent.change(screen.getByTestId('wf.input.amount'), { target: { value: '60000' } });
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'amount_check' } });
    expect(screen.getByTestId('wf.condition.editor.amount_check')).toBeInTheDocument();

    // 支配上游选择器只列必经上游节点，不列 summary/high_summary
    const leftSelect = screen.getByTestId('wf.condition.left.amount_check.0.0') as HTMLSelectElement;
    const optionValues = Array.from(leftSelect.options).map((o) => o.value).filter(Boolean);
    expect(optionValues.some((v) => v.includes('summary'))).toBe(false);
    expect(optionValues.some((v) => v.includes('extract_invoice'))).toBe(true);

    fireEvent.change(screen.getByTestId('wf.condition.right.amount_check.0.0'), {
      target: { value: '100' },
    });
    fireEvent.click(screen.getByTestId('wf.run.button'));

    await waitFor(() => expect(screen.getByTestId('wf.run.status')).toHaveTextContent('已完成'));
    expect(screen.getByTestId('wf.node.card.high_summary')).toHaveAttribute('data-status', 'succeeded');
    expect(screen.getByTestId('wf.node.card.summary')).toHaveAttribute('data-status', 'idle');
    expect(screen.getByTestId('wf.node.card.amount_check')).toHaveAttribute('data-status', 'succeeded');

    const submittedIr = submittedBodies[0]?.ir as WorkflowIR;
    const condNode = submittedIr.nodes.find((n) => n.id === 'amount_check')!;
    const branches = condNode.config.branches as Array<{ conditions: Array<{ right: { content: unknown } }> }>;
    expect(branches[0].conditions[0].right.content).toBe(100);
    expect(submittedBodies[0]?.input).toMatchObject({ amount: 60000 });
  });

  it('小额试运行只高亮 default 分支，校验问题点击定位节点与字段并同步服务端变量目录', async () => {
    const validatePayloads: Record<string, unknown>[] = [];
    const frames =
      sseFrame(1, 'node.completed', { node_id: 'start', title: '开始', output: { amount: 1280 } }) +
      sseFrame(2, 'node.completed', { node_id: 'extract_invoice', title: '发票要素提取', output: { amount: 1280 } }) +
      sseFrame(3, 'node.completed', { node_id: 'verify_invoice', title: '发票查验', output: { verified: true } }) +
      sseFrame(4, 'node.completed', { node_id: 'amount_check', title: '金额分级', output: { branch: 'default' } }) +
      sseFrame(5, 'node.completed', { node_id: 'summary', title: '结果汇总', output: { summary: '常规' } }) +
      sseFrame(6, 'node.completed', { node_id: 'end', title: '结束', output: { branch: 'default' } }) +
      sseFrame(7, 'run.completed', { output: { branch: 'default' } });

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'POST' && url.endsWith('/runs')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ run_id: 'run-cond-ui', thread_id: 't-cond', status: 'pending' }),
        } as unknown as Response;
      }
      if (method === 'POST' && url.endsWith('/validate')) {
        validatePayloads.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            valid: false,
            issues: [
              {
                code: 'ref_not_upstream',
                severity: 'error',
                node_id: 'amount_check',
                field_path: 'config.branches[0].conditions[0].left',
                message_zh: '条件分支不能引用非支配上游字段',
                suggestion_zh: '请改用支配上游金额字段',
              },
            ],
            variable_catalog: {
              amount_check: [
                {
                  node_id: 'extract_invoice',
                  node_title: '发票要素提取',
                  field: 'amount',
                  type: 'number',
                  label: '发票要素提取.amount (number)',
                },
              ],
            },
          }),
        } as unknown as Response;
      }
      if (url.endsWith('/stream')) {
        return mockSseStream(frames);
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);
    // 默认金额即 1280，走小额 default 分支
    fireEvent.click(screen.getByTestId('wf.run.button'));
    await waitFor(() => expect(screen.getByTestId('wf.run.status')).toHaveTextContent('已完成'));
    expect(screen.getByTestId('wf.node.card.summary')).toHaveAttribute('data-status', 'succeeded');
    expect(screen.getByTestId('wf.node.card.high_summary')).toHaveAttribute('data-status', 'idle');

    // 先选中 end 节点再点校验问题，验证能定位回 amount_check 并高亮字段行
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'end' } });
    fireEvent.click(screen.getByTestId('wf.validate.button'));
    await waitFor(() => expect(screen.getByTestId('wf.validation.panel')).toHaveTextContent('条件分支不能引用非支配上游字段'));

    // 服务端 variable_catalog 已同步到变量选择器（只剩 extract_invoice.amount 一项）
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'amount_check' } });
    await waitFor(() => {
      const select = screen.getByTestId('wf.condition.left.amount_check.0.0') as HTMLSelectElement;
      const nonEmpty = Array.from(select.options).filter((o) => o.value !== '');
      expect(nonEmpty).toHaveLength(1);
      expect(nonEmpty[0].textContent).toContain('发票要素提取.amount');
    });

    fireEvent.click(screen.getByTestId('wf.validation.issue.0'));
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('amount_check');
    expect(screen.getByTestId('wf.condition.row.amount_check.0.0')).toHaveAttribute('data-highlighted', 'true');
    expect(validatePayloads).toHaveLength(1);

    // 添加分支 low，再删除该分支：验证 IR 与分支编辑面板状态同步
    fireEvent.click(screen.getByTestId('wf.condition.add-branch.amount_check'));
    expect(screen.getByTestId('wf.condition.handle.amount_check.1')).toHaveValue('low');
    fireEvent.click(screen.getByTestId('wf.condition.remove-branch.amount_check.1'));
    expect(screen.queryByTestId('wf.condition.handle.amount_check.1')).toBeNull();
    expect(screen.getByTestId('wf.condition.handle.amount_check.0')).toHaveValue('high');
  });
});
