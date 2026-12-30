import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { WorkflowIR } from '../types/workflow-ir';

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as unknown as Response;
}

function sseFrame(seq: number, type: string, data: Record<string, unknown>): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: 'run-t17', ts: '2026-12-29T00:00:00Z', type, data })}\n\n`;
}

const CATALOG_PAYLOAD = {
  agents: [
    {
      agent_ref: 'invoice_extractor',
      title: '发票要素提取员',
      input_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          amount: { type: 'number', title: '发票金额' },
          seller: { type: 'string', title: '销售方' },
        },
        required: ['invoice_no', 'amount'],
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          amount: { type: 'number', title: '发票金额' },
          seller: { type: 'string', title: '销售方' },
          category: { type: 'string', title: '费用类别' },
        },
      },
      timeout_seconds: 120,
    },
  ],
  tools: [
    {
      tool_id: 'invoice_verify',
      version: '1.0.0',
      title: '发票真伪查验',
      input_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          amount: { type: 'number', title: '发票金额' },
        },
        required: ['invoice_no'],
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string' },
          verified: { type: 'boolean', title: '查验通过' },
          risk_level: { type: 'string', title: '风险等级' },
        },
      },
      side_effect: 'read',
      timeout_seconds: 30,
    },
  ],
  approver_roles: [
    { approver_role: 'finance_lead', label: '财务主管', approvers: ['user_finance_zhang'] },
    { approver_role: 'risk_officer', label: '风控专员', approvers: ['user_risk_li'] },
  ],
};

describe('票 17：节点中文配置表单、模板选择与变量选择器类型/作用域过滤（B3）', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('AI 助手表单选择预注册模板/补充要求/限额，业务工具按 JSON Schema 渲染入参并过滤类型，保存草稿带上配置', async () => {
    const savedDrafts: Record<string, unknown>[] = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.endsWith('/api/v1/registries')) {
        return jsonResponse(CATALOG_PAYLOAD);
      }
      if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (method === 'GET' && url.endsWith('/versions')) {
        return jsonResponse({ versions: [] });
      }
      if (method === 'PUT' && url.endsWith('/api/v1/workflows/invoice_condition/draft')) {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        savedDrafts.push(body);
        return jsonResponse({ workflow_id: 'invoice_condition', title: '条件分支草稿', draft_ir: body.draft_ir, revision: 1 });
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);
    await waitFor(() => expect(mockFetch).toHaveBeenCalledWith(expect.stringContaining('/api/v1/registries')));

    // AI 助手节点：模板下拉 + 补充要求 + 限额 + 按模板 schema 渲染输入字段
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'extract_invoice' } });
    const templateSelect = screen.getByTestId('wf.agent.template.extract_invoice') as HTMLSelectElement;
    expect(templateSelect).toHaveValue('invoice_extractor');
    expect(Array.from(templateSelect.options).some((option) => option.textContent?.includes('发票要素提取员'))).toBe(true);
    expect(screen.getByTestId('wf.agent.template-meta.extract_invoice')).toHaveTextContent('发票要素提取员');

    fireEvent.change(screen.getByTestId('wf.agent.instructions.extract_invoice'), {
      target: { value: '只提取要素，不编造字段' },
    });
    fireEvent.change(screen.getByTestId('wf.agent.model-limit.extract_invoice'), { target: { value: '5' } });
    fireEvent.change(screen.getByTestId('wf.agent.tool-limit.extract_invoice'), { target: { value: '12' } });
    fireEvent.change(screen.getByTestId('wf.agent.timeout.extract_invoice'), { target: { value: '90' } });

    const invoiceRow = screen.getByTestId('wf.mapping.row.extract_invoice.invoice_no');
    expect(invoiceRow).toHaveTextContent('发票号码');
    expect(invoiceRow).toHaveTextContent('*');
    expect(invoiceRow).toHaveTextContent('string');
    expect(screen.getByTestId('wf.mapping.row.extract_invoice.amount')).toHaveTextContent('发票金额');
    expect(screen.getByTestId('wf.mapping.row.extract_invoice.amount')).toHaveTextContent('number');

    // B3：变量选择器只列支配上游且按目标字段类型过滤（invoice_no 只允许 string，过滤掉 amount number）
    const invoiceRefSelect = screen.getByTestId('wf.mapping.value.extract_invoice.invoice_no') as HTMLSelectElement;
    const invoiceOptionValues = Array.from(invoiceRefSelect.options).map((option) => option.value);
    expect(invoiceOptionValues).toContain(JSON.stringify(['start', 'invoice_no']));
    expect(invoiceOptionValues.some((value) => value.includes('"amount"'))).toBe(false);
    expect(
      Array.from(invoiceRefSelect.options).some((option) => option.textContent?.includes('开始.invoice_no (string)')),
    ).toBe(true);
    expect(screen.getByTestId('wf.mapping.type-hint.extract_invoice.invoice_no')).toHaveTextContent(
      '已按类型过滤 1 个不匹配的上游变量',
    );

    const amountRefSelect = screen.getByTestId('wf.mapping.value.extract_invoice.amount') as HTMLSelectElement;
    expect(Array.from(amountRefSelect.options).map((option) => option.value)).toEqual([JSON.stringify(['start', 'amount'])]);

    // 业务工具节点：工具下拉 + 版本/只读标识 + JSON Schema 入参表单 + 类型过滤
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'verify_invoice' } });
    expect(screen.getByTestId('wf.tool.select.verify_invoice')).toHaveValue('invoice_verify');
    expect(screen.getByTestId('wf.tool.meta.verify_invoice')).toHaveTextContent('版本 1.0.0');
    expect(screen.getByTestId('wf.tool.meta.verify_invoice')).toHaveTextContent('只读操作');
    expect(screen.getByTestId('wf.mapping.row.verify_invoice.invoice_no')).toHaveTextContent('发票号码');
    expect(screen.getByTestId('wf.mapping.row.verify_invoice.invoice_no')).toHaveTextContent('*');
    expect(screen.getByTestId('wf.mapping.row.verify_invoice.amount')).toHaveTextContent('发票金额');
    expect(screen.getByTestId('wf.mapping.row.verify_invoice.amount')).toHaveTextContent('number');

    const verifyAmountSelect = screen.getByTestId('wf.mapping.value.verify_invoice.amount') as HTMLSelectElement;
    const verifyAmountValues = Array.from(verifyAmountSelect.options).map((option) => option.value);
    expect(verifyAmountValues).toContain(JSON.stringify(['start', 'amount']));
    expect(verifyAmountValues).toContain(JSON.stringify(['extract_invoice', 'amount']));
    expect(verifyAmountValues.some((value) => value.includes('invoice_no'))).toBe(false);
    expect(screen.getByTestId('wf.mapping.type-hint.verify_invoice.amount')).toHaveTextContent(
      /已按类型过滤 \d+ 个不匹配的上游变量/,
    );

    // 保存草稿：补充要求/限额/超时与工具版本写入 IR
    fireEvent.click(screen.getByTestId('wf.draft.save'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.status')).toHaveTextContent('revision 1'));
    const draftIr = savedDrafts[0].draft_ir as WorkflowIR;
    const agentNode = draftIr.nodes.find((node) => node.id === 'extract_invoice')!;
    expect(agentNode.config.instructions).toBe('只提取要素，不编造字段');
    expect(agentNode.config.limits).toEqual({ model_call_run_limit: 5, tool_call_run_limit: 12 });
    expect(agentNode.config.timeout_seconds).toBe(90);
    const toolNode = draftIr.nodes.find((node) => node.id === 'verify_invoice')!;
    expect(toolNode.config.tool_version).toBe('1.0.0');
  });

  it('条件分支变量选择器过滤 object/array，审批角色下拉使用 /registries 目录', async () => {
    const savedDrafts: Record<string, unknown>[] = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.endsWith('/api/v1/registries')) {
        return jsonResponse(CATALOG_PAYLOAD);
      }
      if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (method === 'GET' && url.endsWith('/versions')) {
        return jsonResponse({ versions: [] });
      }
      if (method === 'POST' && url.endsWith('/validate')) {
        return jsonResponse({
          valid: true,
          issues: [],
          variable_catalog: {
            amount_check: [
              {
                node_id: 'extract_invoice',
                node_title: '发票要素提取',
                field: 'amount',
                type: 'number',
                label: '发票要素提取.amount (number)',
              },
              {
                node_id: 'extract_invoice',
                node_title: '发票要素提取',
                field: 'meta',
                type: 'object',
                label: '发票要素提取.meta (object)',
              },
              {
                node_id: 'extract_invoice',
                node_title: '发票要素提取',
                field: 'tags',
                type: 'array',
                label: '发票要素提取.tags (array)',
              },
            ],
          },
        });
      }
      if (method === 'PUT' && url.endsWith('/api/v1/workflows/invoice_approval/draft')) {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        savedDrafts.push(body);
        return jsonResponse({ workflow_id: 'invoice_approval', title: '审批草稿', draft_ir: body.draft_ir, revision: 1 });
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'amount_check' } });
    fireEvent.click(screen.getByTestId('wf.validate.button'));
    await waitFor(() => expect(screen.getByTestId('wf.validation.summary')).toHaveTextContent('校验通过'));

    const leftSelect = screen.getByTestId('wf.condition.left.amount_check.0.0') as HTMLSelectElement;
    const nonEmpty = Array.from(leftSelect.options).filter((option) => option.value !== '');
    expect(nonEmpty).toHaveLength(1);
    expect(nonEmpty[0].textContent).toContain('发票要素提取.amount (number)');

    // 加载审批模板后，角色下拉使用 /registries 返回的自定义角色目录
    fireEvent.click(screen.getByTestId('wf.approval.template-button'));
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'finance_approval' } });
    const roleSelect = screen.getByTestId('wf.approval.role.finance_approval') as HTMLSelectElement;
    await waitFor(() => {
      expect(Array.from(roleSelect.options).some((option) => option.value === 'risk_officer')).toBe(true);
    });
    expect(Array.from(roleSelect.options).find((option) => option.value === 'risk_officer')?.textContent).toContain(
      '风控专员',
    );
    fireEvent.change(roleSelect, { target: { value: 'risk_officer' } });
    fireEvent.click(screen.getByTestId('wf.draft.save'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.status')).toHaveTextContent('revision 1'));
    const draftIr = savedDrafts[0].draft_ir as WorkflowIR;
    expect(draftIr.nodes.find((node) => node.id === 'finance_approval')!.config.approver_role).toBe('risk_officer');
  });
});

describe('票 17：属性面板内联标红与检查报告双向定位（B4）', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('报告问题定位到节点字段并内联标红；点击内联错误反向高亮报告条目', async () => {
    const issues = [
      {
        code: 'required_input_unbound',
        severity: 'error',
        node_id: 'verify_invoice',
        field_path: 'config.inputs.invoice_no',
        message_zh: '节点「发票查验」的必填参数「发票号码(invoice_no)」还没有绑定变量或填写常量',
        suggestion_zh: '在该字段下拉框选择一个上游变量,或填入常量值',
      },
      {
        code: 'ref_not_upstream',
        severity: 'error',
        node_id: 'amount_check',
        field_path: 'config.branches[0].conditions[0].left',
        message_zh: '条件分支不能引用非支配上游字段',
        suggestion_zh: '请改用支配上游金额字段',
      },
      {
        code: 'agent_limit_invalid',
        severity: 'error',
        node_id: 'extract_invoice',
        field_path: 'config.limits.model_call_run_limit',
        message_zh: 'AI 助手节点「发票要素提取」的 model_call_run_limit 必须是 1 到 30 之间的整数',
      },
    ];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (method === 'GET' && url.endsWith('/versions')) {
        return jsonResponse({ versions: [] });
      }
      if (method === 'POST' && url.endsWith('/validate')) {
        return jsonResponse({ valid: false, issues });
      }
      throw new Error(`unexpected fetch: ${method} ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);
    fireEvent.click(screen.getByTestId('wf.validate.button'));
    await waitFor(() => expect(screen.getByTestId('wf.validation.panel')).toHaveTextContent('必填参数'));

    // 报告 → 字段：选中 verify_invoice 后其 invoice_no 字段内联标红
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'verify_invoice' } });
    const row = screen.getByTestId('wf.mapping.row.verify_invoice.invoice_no');
    expect(row).toHaveAttribute('data-has-error', 'true');
    expect(row).toHaveClass('wf-field-invalid');
    const inlineError = screen.getByTestId('wf.mapping.error.verify_invoice.invoice_no');
    expect(inlineError).toHaveTextContent('必填参数「发票号码(invoice_no)」还没有绑定变量或填写常量');

    // 字段 → 报告：点击内联错误，对应报告条目高亮
    fireEvent.click(inlineError);
    expect(screen.getByTestId('wf.validation.issue.0')).toHaveAttribute('data-highlighted', 'true');
    expect(screen.getByTestId('wf.validation.issue.0')).toHaveClass('wf-validation-item--active');
    expect(row).toHaveAttribute('data-highlighted', 'true');

    // 报告 → 条件字段：点击条件问题，定位到 amount_check 并高亮条件行 + 内联错误
    fireEvent.click(screen.getByTestId('wf.validation.issue.1'));
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('amount_check');
    const conditionRow = screen.getByTestId('wf.condition.row.amount_check.0.0');
    expect(conditionRow).toHaveAttribute('data-highlighted', 'true');
    expect(conditionRow).toHaveAttribute('data-has-error', 'true');
    expect(screen.getByTestId('wf.condition.error.amount_check.0.0.0')).toHaveTextContent('条件分支不能引用非支配上游字段');

    // 点击条件内联错误反向高亮报告条目 1
    fireEvent.click(screen.getByTestId('wf.condition.error.amount_check.0.0.0'));
    expect(screen.getByTestId('wf.validation.issue.1')).toHaveAttribute('data-highlighted', 'true');

    // 报告 → AI 助手限额字段：内联标红
    fireEvent.click(screen.getByTestId('wf.validation.issue.2'));
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('extract_invoice');
    const limitError = screen.getByTestId('wf.agent.limits-error.extract_invoice.0');
    expect(limitError).toHaveTextContent('model_call_run_limit 必须是 1 到 30 之间的整数');
    fireEvent.click(limitError);
    expect(screen.getByTestId('wf.validation.issue.2')).toHaveAttribute('data-highlighted', 'true');
  });
});

describe('票 17：撤销/重做、节点复制删除与只读运行态（B7）', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('节点库禁 expression/code，添加/复制/删除节点与 Ctrl+Z / Shift+Ctrl+Z 撤销重做，输入框内不劫持快捷键', async () => {
    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (url.endsWith('/versions')) {
        return jsonResponse({ versions: [] });
      }
      throw new Error(`unexpected fetch: ${url}`);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);

    // 节点库不提供 expression/code 节点
    const librarySelect = screen.getByTestId('wf.node.library.select') as HTMLSelectElement;
    const libraryValues = Array.from(librarySelect.options).map((option) => option.value);
    expect(libraryValues).toContain('agent');
    expect(libraryValues).not.toContain('expression');
    expect(libraryValues).not.toContain('code');

    // 添加节点
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'verify_invoice' } });
    fireEvent.click(screen.getByTestId('wf.node.library.add'));
    expect(screen.getByTestId('wf.node.card.agent_2')).toBeInTheDocument();
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('agent_2');
    expect(screen.getByTestId('wf.agent.editor.agent_2')).toBeInTheDocument();

    // 撤销按钮移除节点，重做按钮恢复
    fireEvent.click(screen.getByTestId('wf.undo.button'));
    expect(screen.queryByTestId('wf.node.card.agent_2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('wf.agent.editor.agent_2')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('wf.redo.button'));
    expect(screen.getByTestId('wf.node.card.agent_2')).toBeInTheDocument();

    // 快捷键撤销/重做（画布外）
    fireEvent.keyDown(window, { key: 'z', ctrlKey: true });
    expect(screen.queryByTestId('wf.node.card.agent_2')).not.toBeInTheDocument();
    fireEvent.keyDown(window, { key: 'z', ctrlKey: true, shiftKey: true });
    expect(screen.getByTestId('wf.node.card.agent_2')).toBeInTheDocument();

    // 输入框内 Ctrl+Z 不触发画布撤销
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'verify_invoice' } });
    fireEvent.change(screen.getByTestId('wf.mapping.mode.verify_invoice.amount'), { target: { value: 'constant' } });
    const amountInput = screen.getByTestId('wf.mapping.value.verify_invoice.amount') as HTMLInputElement;
    fireEvent.change(amountInput, { target: { value: '999' } });
    const notPrevented = fireEvent.keyDown(amountInput, { key: 'z', ctrlKey: true });
    expect(notPrevented).toBe(true);
    expect(amountInput).toHaveValue('999');
    expect(screen.getByTestId('wf.node.card.agent_2')).toBeInTheDocument();

    // 复制节点与删除节点
    fireEvent.click(screen.getByTestId('wf.node.duplicate'));
    expect(screen.getByTestId('wf.node.card.tool_2')).toBeInTheDocument();
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('tool_2');
    expect(screen.getByTestId('wf.tool.select.tool_2')).toHaveValue('invoice_verify');
    fireEvent.click(screen.getByTestId('wf.node.delete'));
    expect(screen.queryByTestId('wf.node.card.tool_2')).not.toBeInTheDocument();
    expect(screen.getByTestId('wf.inspector.node-select')).not.toHaveValue('tool_2');

    // 删除后撤销可恢复
    fireEvent.click(screen.getByTestId('wf.undo.button'));
    expect(screen.getByTestId('wf.node.card.tool_2')).toBeInTheDocument();
  });

  it('试运行进行中画布与编辑入口切换为只读，运行完成后恢复', async () => {
    let releaseStream!: () => void;
    const streamGate = new Promise<void>((resolve) => {
      releaseStream = resolve;
    });
    const encoder = new TextEncoder();
    const frames =
      sseFrame(1, 'run.started', { workflow_id: 'invoice_condition' }) +
      sseFrame(2, 'run.completed', { output: { branch: 'default' } });

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.includes('/api/v1/interrupts?')) {
        return jsonResponse({ interrupts: [] });
      }
      if (method === 'GET' && url.endsWith('/versions')) {
        return jsonResponse({ versions: [] });
      }
      if (method === 'POST' && url.endsWith('/runs')) {
        return jsonResponse({ run_id: 'run-t17', thread_id: 'thread-t17', status: 'pending', mode: 'draft' });
      }
      if (url.endsWith('/stream')) {
        let sent = false;
        return {
          ok: true,
          status: 200,
          body: {
            getReader: () => ({
              async read(): Promise<{ value: Uint8Array | undefined; done: boolean }> {
                if (!sent) {
                  sent = true;
                  await streamGate;
                  return { value: encoder.encode(frames), done: false };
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
    fireEvent.change(screen.getByTestId('wf.inspector.node-select'), { target: { value: 'verify_invoice' } });
    fireEvent.click(screen.getByTestId('wf.run.button'));

    await waitFor(() => expect(screen.getByTestId('wf.readonly.banner')).toBeInTheDocument());
    expect(screen.getByTestId('wf.node.library.add')).toBeDisabled();
    expect(screen.getByTestId('wf.node.duplicate')).toBeDisabled();
    expect(screen.getByTestId('wf.node.delete')).toBeDisabled();
    expect(screen.getByTestId('wf.undo.button')).toBeDisabled();
    expect(screen.getByTestId('wf.tool.select.verify_invoice')).toBeDisabled();
    expect(screen.getByTestId('wf.mapping.mode.verify_invoice.invoice_no')).toBeDisabled();
    expect(screen.getByTestId('wf.draft.save')).toBeDisabled();
    expect(screen.getByTestId('wf.publish.button')).toBeDisabled();

    await act(async () => {
      releaseStream();
    });
    await waitFor(() => expect(screen.queryByTestId('wf.readonly.banner')).not.toBeInTheDocument());
    expect(screen.getByTestId('wf.node.library.add')).toBeEnabled();
    expect(screen.getByTestId('wf.tool.select.verify_invoice')).toBeEnabled();
    expect(screen.getByTestId('wf.draft.save')).toBeEnabled();
  });
});
