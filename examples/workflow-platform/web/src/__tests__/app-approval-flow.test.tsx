import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { ApprovalInterrupt, WorkflowIR } from '../types/workflow-ir';
import { INVOICE_APPROVAL_IR } from '../templates/invoice';

function sseFrame(seq: number, type: string, data: Record<string, unknown>, runId = 'run-appr-ui'): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: runId, ts: '2026-12-28T00:00:00Z', type, data })}\n\n`;
}

function mockSseStream(frames: string): Response {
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

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as unknown as Response;
}

interface MockOptions {
  failFirstResume?: boolean;
  initialTodos?: ApprovalInterrupt[];
}

function setupApprovalFetchMock(options: MockOptions = {}) {
  const requests: Array<{ method: string; url: string; body?: Record<string, unknown>; headers?: Record<string, string> }> = [];
  let resumeCalls = 0;
  let streamCalls = 0;

  const initialFrames =
    sseFrame(1, 'run.started', { workflow_id: 'invoice_approval' }) +
    sseFrame(2, 'node.started', { node_id: 'extract_invoice', title: '发票要素提取' }) +
    sseFrame(3, 'node.completed', { node_id: 'extract_invoice', title: '发票要素提取', output: { amount: 88000 } }) +
    sseFrame(8, 'interrupt', {
      interrupt_id: 'int-ui-001',
      node_id: 'finance_approval',
      title: '财务主管审批',
      approver_role: 'finance_lead',
      payload: { invoice_no: 'INV-UI-880', amount: 88000, verified: true },
    });

  const resumedFrames =
    sseFrame(9, 'run.resumed', { interrupt_id: 'int-ui-001', node_id: 'finance_approval', decision: 'approve' }) +
    sseFrame(10, 'node.completed', { node_id: 'finance_approval', title: '财务主管审批', output: { decision: 'approve', comment: '放行' } }) +
    sseFrame(11, 'node.started', { node_id: 'approved_summary', title: '审批通过结果' }) +
    sseFrame(12, 'node.completed', { node_id: 'approved_summary', title: '审批通过结果', output: { result: 'approved' } }) +
    sseFrame(13, 'node.completed', { node_id: 'end', title: '结束', output: { amount: 88000 } }) +
    sseFrame(14, 'run.completed', { output: { amount: 88000, result: 'approved' } });

  const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
    const headers = (init?.headers ?? {}) as Record<string, string>;
    requests.push({ method, url, body, headers });

    if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
      return jsonResponse({ interrupts: options.initialTodos ?? [] });
    }
    if (method === 'POST' && url.endsWith('/runs')) {
      return jsonResponse({ run_id: 'run-appr-ui', thread_id: 'thread-ui-1', status: 'pending' });
    }
    if (url.endsWith('/stream')) {
      streamCalls += 1;
      return streamCalls === 1 ? mockSseStream(initialFrames) : mockSseStream(resumedFrames);
    }
    if (method === 'POST' && url.includes('/resume')) {
      resumeCalls += 1;
      if (options.failFirstResume && resumeCalls === 1) {
        return jsonResponse({ detail: '模拟网络抖动，请稍后重试' }, 500);
      }
      return jsonResponse({ run_id: 'run-appr-ui', status: 'succeeded' });
    }
    throw new Error(`unexpected fetch: ${method} ${url}`);
  });
  vi.stubGlobal('fetch', mockFetch);
  return { requests, getResumeCalls: () => resumeCalls };
}

describe('票 14：工作台审批试运行、等待徽标、审批待办面板、恢复流续订与草稿保存读取', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('加载审批模板 → interrupt 等待审批徽标与待办摘要 → 失败重试复用 request_id → 通过后恢复事件继续高亮', async () => {
    const { requests } = setupApprovalFetchMock({ failFirstResume: true });
    render(<App initialDemoPresets />);

    fireEvent.click(screen.getByTestId('wf.approval.template-button'));
    expect(screen.getByTestId('wf.node.card.finance_approval')).toBeInTheDocument();
    expect(screen.getByTestId('wf.template.select')).toHaveValue('invoice_approval');

    fireEvent.change(screen.getByTestId('wf.input.amount'), { target: { value: '88000' } });
    await act(async () => {
      fireEvent.click(screen.getByTestId('wf.run.button'));
    });

    await waitFor(() => {
      expect(screen.getByTestId('wf.node.card.finance_approval')).toHaveAttribute('data-status', 'waiting');
    });
    expect(screen.getByTestId('wf.node.card.finance_approval')).toHaveClass('wf-node-card--waiting');
    expect(screen.getByTestId('wf.node.status.finance_approval')).toHaveTextContent('等待审批');
    expect(screen.getByTestId('wf.todo.item.int-ui-001')).toBeInTheDocument();
    expect(screen.getByTestId('wf.todo.payload.int-ui-001')).toHaveTextContent('88000');
    expect(screen.getByTestId('wf.todo.payload.int-ui-001')).toHaveTextContent('INV-UI-880');
    expect(screen.getByTestId('wf.run.status')).toHaveTextContent('等待审批');

    // 未走到的分支不因 interrupt 而高亮成功。
    expect(screen.getByTestId('wf.node.card.approved_summary')).toHaveAttribute('data-status', 'idle');

    fireEvent.change(screen.getByTestId('wf.todo.comment.int-ui-001'), { target: { value: '符合预算' } });
    fireEvent.click(screen.getByTestId('wf.todo.approve.int-ui-001'));

    await waitFor(() => expect(screen.getByTestId('wf.todo.error')).toHaveTextContent('模拟网络抖动'));
    expect(screen.getByTestId('wf.todo.item.int-ui-001')).toBeInTheDocument();
    const approveBtn = screen.getByTestId('wf.todo.approve.int-ui-001') as HTMLButtonElement;
    expect(approveBtn.disabled).toBe(false);

    // Retry after failure -> same request_id reused; success removes todo and reconnects SSE with Last-Event-ID.
    fireEvent.click(approveBtn);
    await waitFor(() => expect(screen.getByTestId('wf.node.card.approved_summary')).toHaveAttribute('data-status', 'succeeded'));

    expect(screen.queryByTestId('wf.todo.item.int-ui-001')).toBeNull();
    expect(screen.getByTestId('wf.node.card.finance_approval')).toHaveAttribute('data-status', 'succeeded');
    expect(screen.getByTestId('wf.node.card.rejected_summary')).toHaveAttribute('data-status', 'idle');
    expect(screen.getByTestId('wf.run.status')).toHaveTextContent('已完成');
    expect(screen.getByTestId('wf.run.output')).toHaveTextContent('approved');

    const resumePosts = requests.filter((r) => r.method === 'POST' && r.url.includes('/resume'));
    expect(resumePosts).toHaveLength(2);
    expect(resumePosts[0].url).toContain('/api/v1/runs/run-appr-ui/interrupts/int-ui-001/resume');
    expect(resumePosts[0].body).toMatchObject({ decision: 'approve', comment: '符合预算' });
    expect(typeof resumePosts[0].body?.request_id).toBe('string');
    expect(resumePosts[1].body?.request_id).toBe(resumePosts[0].body?.request_id);

    const streamGets = requests.filter((r) => r.url.endsWith('/stream'));
    expect(streamGets).toHaveLength(2);
    expect(streamGets[1].headers?.['Last-Event-ID']).toBe('8');
  });

  it('点击驳回按钮发送 reject 决策与 request_id', async () => {
    const { requests } = setupApprovalFetchMock();
    render(<App initialDemoPresets />);
    fireEvent.change(screen.getByTestId('wf.template.select'), { target: { value: 'invoice_approval' } });
    await act(async () => {
      fireEvent.click(screen.getByTestId('wf.run.button'));
    });
    await waitFor(() => expect(screen.getByTestId('wf.todo.item.int-ui-001')).toBeInTheDocument());
    fireEvent.click(screen.getByTestId('wf.todo.reject.int-ui-001'));

    await waitFor(() => {
      expect(requests.some((r) => r.method === 'POST' && r.url.includes('/resume'))).toBe(true);
    });
    const resumePost = requests.find((r) => r.method === 'POST' && r.url.includes('/resume'))!;
    expect(resumePost.body?.decision).toBe('reject');
    expect(typeof resumePost.body?.request_id).toBe('string');
  });

  it('右侧审批编辑器只列支配上游字段、勾选同步 IR，并支持保存/加载草稿 round-trip', async () => {
    const savedDrafts: Record<string, unknown>[] = [];
    const customDraft = structuredClone(INVOICE_APPROVAL_IR);
    const customApproval = customDraft.nodes.find((n) => n.id === 'finance_approval')!;
    customApproval.config.title = '跨实例读回的审批标题';

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (method === 'PUT' && url.endsWith('/api/v1/workflows/invoice_approval/draft')) {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        savedDrafts.push(body);
        return jsonResponse({ workflow_id: 'invoice_approval', title: '审批草稿', draft_ir: body.draft_ir, revision: 3 });
      }
      if (method === 'GET' && url.endsWith('/api/v1/workflows/invoice_approval/draft')) {
        return jsonResponse({ workflow_id: 'invoice_approval', title: '审批草稿', draft_ir: customDraft, revision: 4 });
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);
    fireEvent.click(screen.getByTestId('wf.approval.add-node'));
    // 添加审批节点按钮在画布上插入新 approval 节点
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('approval_1');
    expect(screen.getByTestId('wf.approval.editor.approval_1')).toBeInTheDocument();

    // 切回完整审批模板验证支配上游字段过滤与 payload_fields 勾选
    fireEvent.change(screen.getByTestId('wf.template.select'), { target: { value: 'invoice_approval' } });
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'finance_approval' } });
    const fieldsContainer = screen.getByTestId('wf.approval.fields.finance_approval');
    expect(fieldsContainer.textContent).not.toContain('approved_summary');
    expect(fieldsContainer.textContent).not.toContain('小额免审结果');
    expect(fieldsContainer.textContent).toContain('发票要素提取.amount');

    // amount 默认已勾选，取消后再勾选；额外勾选未默认选中的 category 字段
    const amountCheckbox = screen.getByTestId('wf.approval.field.finance_approval.amount') as HTMLInputElement;
    expect(amountCheckbox.checked).toBe(true);
    fireEvent.click(amountCheckbox);
    fireEvent.click(amountCheckbox);
    const categoryCheckbox = screen.getByTestId('wf.approval.field.finance_approval.category') as HTMLInputElement;
    expect(categoryCheckbox.checked).toBe(false);
    fireEvent.click(categoryCheckbox);
    expect(categoryCheckbox.checked).toBe(true);

    fireEvent.change(screen.getByTestId('wf.approval.title.finance_approval'), { target: { value: '财务总监特批' } });
    fireEvent.change(screen.getByTestId('wf.approval.role.finance_approval'), { target: { value: 'general_manager' } });

    fireEvent.click(screen.getByTestId('wf.draft.save'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.status')).toHaveTextContent('revision 3'));
    const draftIr = savedDrafts[0].draft_ir as WorkflowIR;
    const savedApproval = draftIr.nodes.find((n) => n.id === 'finance_approval')!;
    expect(savedApproval.config.title).toBe('财务总监特批');
    expect(savedApproval.config.approver_role).toBe('general_manager');
    expect(savedApproval.config.payload_fields).toContain('category');
    expect(savedApproval.config.payload_fields).toContain('amount');
    expect(draftIr.edges.find((e) => e.id === 'edge_approval_approve')?.source_handle).toBe('approve');
    expect(draftIr.edges.find((e) => e.id === 'edge_approval_reject')?.source_handle).toBe('reject');

    fireEvent.click(screen.getByTestId('wf.draft.load'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.status')).toHaveTextContent('revision 4'));
    expect(screen.getByTestId('wf.node.title.finance_approval')).toHaveTextContent('跨实例读回的审批标题');
  });
});
