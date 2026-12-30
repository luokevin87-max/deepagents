import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { DynamicWorkflowsPanel } from '../dynamic-workflows';
import { formatApprovalPayloadSummary } from '../approval-todo-panel';

describe('默认无发票工作台与动态计划人话视图', () => {
  beforeEach(() => {
    window.history.replaceState({}, '', '/');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.history.replaceState({}, '', '/');
  });

  it('默认模式首屏、模板下拉与新增节点均不含发票，演示开关开启后恢复内置发票样例', () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('offline unit test');
      }),
    );
    render(<App />);

    const select = screen.getByTestId('wf.template.select') as HTMLSelectElement;
    const values = Array.from(select.querySelectorAll('option')).map((o) => o.value);
    expect(values).toEqual(['generic_approval', 'contract_clause_review', 'expense_reimbursement']);
    expect(screen.queryByTestId('wf.input.invoice_no')).toBeNull();
    expect(screen.queryByTestId('wf.approval.template-button')).toBeNull();

    const designer = screen.getByTestId('wf.designer.view');
    expect(designer.textContent).not.toContain('发票');
    expect(designer.textContent).not.toContain('invoice_');

    const inspectorSelect = screen.getByTestId('wf.inspector.node-select') as HTMLSelectElement;
    const beforeAdd = inspectorSelect.querySelectorAll('option').length;

    fireEvent.click(screen.getByTestId('wf.palette.add.tool'));
    const afterToolAdd = (screen.getByTestId('wf.inspector.node-select') as HTMLSelectElement).querySelectorAll('option').length;
    expect(afterToolAdd).toBe(beforeAdd + 1);
    expect(screen.getByTestId('wf.inspector').textContent).toContain('合同条款风险筛查');
    expect(screen.getByTestId('wf.inspector').textContent).not.toContain('发票');

    fireEvent.click(screen.getByTestId('wf.palette.add.agent'));
    expect(screen.getByTestId('wf.inspector').textContent).toContain('合同条款要素提取员');
    expect(screen.getByTestId('wf.inspector').textContent).not.toContain('发票');

    fireEvent.change(screen.getByTestId('wf.node.library.select'), { target: { value: 'assign' } });
    fireEvent.click(screen.getByTestId('wf.node.library.add'));
    const afterAssignAdd = (screen.getByTestId('wf.inspector.node-select') as HTMLSelectElement).querySelectorAll('option').length;
    expect(afterAssignAdd).toBe(afterToolAdd + 2);

    fireEvent.click(screen.getByTestId('wf.demo-presets.toggle'));
    const valuesAfter = Array.from(select.querySelectorAll('option')).map((o) => o.value);
    expect(valuesAfter).toContain('invoice_approval');
    expect(screen.getByTestId('wf.approval.template-button')).toBeTruthy();
  });

  it('审批摘要里的 amount 仅在发票上下文中显示为发票金额', () => {
    expect(formatApprovalPayloadSummary({ request_title: '采购申请', amount: 20000 })).not.toContain('发票');
    expect(formatApprovalPayloadSummary({ request_title: '采购申请', amount: 20000 })).toContain('金额(amount): 20000');
    expect(formatApprovalPayloadSummary({ invoice_no: 'INV-1', amount: 80000 })).toContain('发票金额(amount): 80000');
  });

  it('URL ?demo=1 参数可直接启用内置演示样例', () => {
    window.history.replaceState({}, '', '/?demo=1');
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('offline unit test');
      }),
    );
    render(<App />);
    expect((screen.getByTestId('wf.demo-presets.toggle') as HTMLInputElement).checked).toBe(true);
    expect(screen.getByTestId('wf.approval.template-button')).toBeTruthy();
  });

  it('动态工作流起草结果以阶段步骤与子代理卡片呈现，JS 源码默认折叠且可展开', async () => {
    const script = 'const meta = { name: "report", phases: ["准备", "执行"] };\nreturn 1;';
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      const json = (status: number, body: unknown) =>
        ({ ok: status < 300, status, json: async () => body }) as Response;
      if (url.endsWith('/api/v1/dynamic-workflows/draft') && method === 'POST') {
        return json(200, {
          script,
          meta: { name: 'report', phases: ['准备', '执行'] },
          sha256: 'a'.repeat(64),
          roster: ['analyst', 'reviewer'],
          dry_run_summary: { phases: ['准备', '执行'], duration_ms: 8, task_count: 0 },
          attempts: 1,
          approved: false,
        });
      }
      if (url.endsWith('/api/v1/dynamic-workflows') && method === 'GET') {
        return json(200, { assets: [] });
      }
      return json(404, { detail: 'not found' });
    });
    vi.stubGlobal('fetch', mockFetch);
    render(<DynamicWorkflowsPanel apiBase="http://api.test" />);

    fireEvent.change(screen.getByTestId('dyn.goal.input'), { target: { value: '起草供应商核查流程' } });
    fireEvent.click(screen.getByTestId('dyn.draft.button'));
    await screen.findByTestId('dyn.draft.result');

    expect(document.querySelectorAll('.wf-phase-step')).toHaveLength(2);
    expect(document.querySelectorAll('.wf-roster-chip')).toHaveLength(2);
    expect(screen.getByTestId('dyn.draft.dry-run').textContent).toContain('task_count=0');

    const details = document.querySelector('.wf-code-details') as HTMLDetailsElement | null;
    expect(details).not.toBeNull();
    expect(details?.open).toBe(false);
    const preview = screen.getByLabelText('起草脚本预览') as HTMLTextAreaElement;
    expect(details?.contains(preview)).toBe(true);
    expect(preview.value).toBe(script);

    fireEvent.click(screen.getByText(/查看底层执行脚本/));
    expect(details?.open).toBe(true);
  });
});
