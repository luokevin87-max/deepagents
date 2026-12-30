import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { FALLBACK_BUSINESS_TEMPLATES, mergeBusinessTemplates } from '../business-templates';
import { fetchBusinessTemplates } from '../api/workflow-api';

describe('生产硬化中文业务模板目录与画布加载', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('API 抛错时静默回退内置目录, 保留原 4 个 option 并展示新中文模板与操作说明', async () => {
    const mockFetch = vi.fn(async () => {
      throw new Error('backend offline in unit test');
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);
    const select = screen.getByTestId('wf.template.select') as HTMLSelectElement;
    const values = Array.from(select.querySelectorAll('option')).map((o) => o.value);
    expect(values).toEqual(
      expect.arrayContaining([
        'invoice_condition',
        'invoice_minimal',
        'invoice_approval',
        'invoice_parallel',
        'contract_clause_review',
        'expense_reimbursement',
      ]),
    );
    expect(values.filter((v) => v === 'invoice_approval')).toHaveLength(1);

    fireEvent.change(select, { target: { value: 'contract_clause_review' } });
    expect(select).toHaveValue('contract_clause_review');
    expect(screen.getByTestId('wf.template.guide')).toHaveTextContent('总经理');
    expect(screen.getByTestId('wf.template.guide')).toHaveTextContent('防错提示');

    fireEvent.change(select, { target: { value: 'expense_reimbursement' } });
    expect(select).toHaveValue('expense_reimbursement');
    expect(screen.getByTestId('wf.template.guide')).toHaveTextContent('部门经理');
    expect(screen.getByTestId('wf.template.guide')).toHaveTextContent('dept_manager');
  });

  it('拉取到远端模板目录后合并覆盖指南且画布加载对应 IR', async () => {
    const customGuide = '远端定制操作说明: 合同金额十万或风险条款进入总经理复核。';
    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/v1/templates')) {
        const custom = FALLBACK_BUSINESS_TEMPLATES.filter((i) => i.key === 'contract_clause_review').map(
          (i) => ({ ...i, operation_guide_zh: customGuide }),
        );
        return {
          ok: true,
          status: 200,
          json: async () => ({ templates: custom }),
        } as unknown as Response;
      }
      throw new Error(`mock uncovered url: ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App />);
    const select = screen.getByTestId('wf.template.select');
    fireEvent.change(select, { target: { value: 'contract_clause_review' } });
    await waitFor(() => {
      expect(screen.getByTestId('wf.template.guide')).toHaveTextContent(customGuide);
    });
    expect(select).toHaveValue('contract_clause_review');
  });

  it('mergeBusinessTemplates 过滤非法项并保留内置 fallback, fetchBusinessTemplates 非 2xx 抛错', async () => {
    const merged = mergeBusinessTemplates([null, { key: 'broken' }, ...FALLBACK_BUSINESS_TEMPLATES]);
    expect(merged.map((m) => m.key).sort()).toEqual(
      ['contract_clause_review', 'expense_reimbursement', 'invoice_approval'].sort(),
    );
    const fallbackOnly = mergeBusinessTemplates(null);
    expect(fallbackOnly.length).toBeGreaterThanOrEqual(2);
    expect(fallbackOnly.every((item) => item.ir.nodes.length > 0)).toBe(true);

    const failingFetch = vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}) })) as unknown as typeof fetch;
    await expect(fetchBusinessTemplates('http://localhost:8000', failingFetch)).rejects.toThrow();
  });

  function setupRunMock() {
    const runBodies: Array<Record<string, unknown>> = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'POST' && url.endsWith('/runs')) {
        runBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        return {
          ok: true,
          status: 200,
          json: async () => ({ run_id: `run-biz-${runBodies.length}`, thread_id: 'thread-biz', status: 'pending' }),
        } as unknown as Response;
      }
      if (url.endsWith('/stream')) {
        return {
          ok: true,
          status: 200,
          body: { getReader: () => ({ read: async () => ({ value: undefined, done: true }) }) },
        } as unknown as Response;
      }
      if (url.endsWith('/api/v1/templates')) {
        return { ok: true, status: 200, json: async () => ({ templates: FALLBACK_BUSINESS_TEMPLATES }) } as unknown as Response;
      }
      return { ok: false, status: 404, json: async () => ({}) } as unknown as Response;
    });
    vi.stubGlobal('fetch', mockFetch);
    return runBodies;
  }

  it('选择合同模板后动态渲染合同字段, 提交用户输入的 contract_no/amount/seller 且不含 invoice_no', async () => {
    const runBodies = setupRunMock();
    render(<App />);
    fireEvent.change(screen.getByTestId('wf.template.select'), { target: { value: 'contract_clause_review' } });

    expect(screen.queryByTestId('wf.input.invoice_no')).toBeNull();
    const contractNoInput = screen.getByTestId('wf.input.contract_no');
    const sellerInput = screen.getByTestId('wf.input.seller');
    const amountInput = screen.getByTestId('wf.input.amount');
    expect((sellerInput as HTMLInputElement).value).toBe('示例科技有限公司');

    fireEvent.change(contractNoInput, { target: { value: 'HT-CUSTOM-99' } });
    fireEvent.change(sellerInput, { target: { value: '测试相对方有限公司' } });
    fireEvent.change(amountInput, { target: { value: '66000' } });
    fireEvent.click(screen.getByTestId('wf.run.button'));

    await waitFor(() => expect(runBodies).toHaveLength(1));
    const input = runBodies[0].input as Record<string, unknown>;
    expect(input).toEqual({ contract_no: 'HT-CUSTOM-99', amount: 66000, seller: '测试相对方有限公司' });
    expect(input).not.toHaveProperty('invoice_no');
  });

  it('选择费用报销模板后提交 expense_no/applicant/amount 且不含 invoice_no', async () => {
    const runBodies = setupRunMock();
    render(<App />);
    fireEvent.change(screen.getByTestId('wf.template.select'), { target: { value: 'expense_reimbursement' } });

    expect(screen.queryByTestId('wf.input.invoice_no')).toBeNull();
    expect(screen.queryByTestId('wf.input.contract_no')).toBeNull();
    expect(screen.getByTestId('wf.input.expense_no')).toBeTruthy();
    expect(screen.getByTestId('wf.input.applicant')).toBeTruthy();

    fireEvent.change(screen.getByTestId('wf.input.expense_no'), { target: { value: 'BX-CUSTOM-7' } });
    fireEvent.change(screen.getByTestId('wf.input.applicant'), { target: { value: '李四' } });
    fireEvent.change(screen.getByTestId('wf.input.amount'), { target: { value: '12000' } });
    fireEvent.click(screen.getByTestId('wf.run.button'));

    await waitFor(() => expect(runBodies).toHaveLength(1));
    const input = runBodies[0].input as Record<string, unknown>;
    expect(input).toEqual({ expense_no: 'BX-CUSTOM-7', amount: 12000, applicant: '李四' });
    expect(input).not.toHaveProperty('invoice_no');
  });

  it('清空必填的 contract_no 后点试运行在前端拦截并提示必填项, 不发出 /runs 请求', async () => {
    const runBodies = setupRunMock();
    render(<App />);
    fireEvent.change(screen.getByTestId('wf.template.select'), { target: { value: 'contract_clause_review' } });
    fireEvent.change(screen.getByTestId('wf.input.contract_no'), { target: { value: '' } });
    fireEvent.click(screen.getByTestId('wf.run.button'));

    await waitFor(() => expect(screen.getByTestId('wf.run.error')).toHaveTextContent('合同编号'));
    expect(screen.getByTestId('wf.run.error')).toHaveTextContent('contract_no');
    expect(runBodies).toHaveLength(0);
  });
});
