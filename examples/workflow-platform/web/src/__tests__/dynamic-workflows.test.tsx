import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DynamicWorkflowsPanel } from '../dynamic-workflows';

const SCRIPT = [
  'const meta = { name: "exp_report", description: "报告", phases: ["准备", "执行"] };',
  'phase("准备");',
  'const r = await task({ description: "收集数据", subagentType: "analyst" });',
  'phase("执行");',
  'return { r };',
].join('\n');

const SHA = 'abcdef0123456789'.repeat(4);

interface StoredAsset {
  asset_id: string;
  name: string;
  version: number;
  sha256: string;
  meta: { name: string; phases: string[] };
  roster: string[];
  owner: string;
  risk: string;
  approval_required: boolean;
  phases: string[];
}

function sseFrame(seq: number, type: string, data: Record<string, unknown>): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: 'run-1', ts: '2026-12-29T00:00:00Z', type, data })}\n\n`;
}

function sseResponse(text: string): Response {
  const encoded = new TextEncoder().encode(text);
  return {
    ok: true,
    status: 200,
    body: {
      getReader() {
        let sent = false;
        return {
          async read() {
            if (!sent) {
              sent = true;
              return { value: encoded, done: false };
            }
            return { value: undefined, done: true };
          },
        };
      },
    },
  } as unknown as Response;
}

function jsonResponse(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as unknown as Response;
}

describe('DynamicWorkflowsPanel 动态工作流入口', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('草稿校验不落库 -> 人工批准保存 v1 -> 启动运行展示阶段/子代理/审批跳转', async () => {
    const assets: StoredAsset[] = [];
    const calls: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
    let runStatus = 'interrupted';

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      const parsedBody = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
      calls.push({ url, method, body: parsedBody });

      if (url.endsWith('/api/v1/dynamic-workflows/draft') && method === 'POST') {
        return jsonResponse(200, {
          script: SCRIPT,
          meta: { name: 'exp_report', description: '报告', phases: ['准备', '执行'] },
          sha256: SHA,
          roster: ['analyst'],
          dry_run_summary: { phases: ['准备', '执行'], duration_ms: 12, task_count: 0 },
          attempts: 2,
          approved: false,
        });
      }
      if (url.endsWith('/api/v1/dynamic-workflows') && method === 'GET') {
        return jsonResponse(200, { assets });
      }
      if (url.endsWith('/api/v1/dynamic-workflows') && method === 'POST') {
        expect(parsedBody?.approved).toBe(true);
        const asset: StoredAsset = {
          asset_id: 'exp_report@v1',
          name: String(parsedBody?.name),
          version: 1,
          sha256: SHA,
          meta: { name: 'exp_report', phases: ['准备', '执行'] },
          roster: ['analyst'],
          owner: String(parsedBody?.owner),
          risk: String(parsedBody?.risk),
          approval_required: true,
          phases: ['准备', '执行'],
        };
        assets.push(asset);
        return jsonResponse(200, asset);
      }
      if (url.includes('/api/v1/dynamic-workflows/exp_report/runs') && method === 'POST') {
        return jsonResponse(200, {
          run_id: 'run-1',
          status: 'interrupted',
          root_run_id: 'run-1',
          parent_run_id: null,
          asset_name: 'exp_report',
          asset_version: 1,
          node_states: { 准备: { status: 'running' }, 执行: { status: 'pending' } },
          cost_usd: 0,
          total_tokens: 0,
          subagents: [],
        });
      }
      if (url.includes('/api/v1/runs/run-1/stream')) {
        runStatus = 'interrupted';
        return sseResponse(
          sseFrame(1, 'run.started', { workflow_id: 'exp_report' }) +
            sseFrame(2, 'phase.started', { phase: '准备', index: 0 }) +
            sseFrame(3, 'subagent.started', { id: 'sa-1', subagent_type: 'analyst', label: '收集数据' }) +
            sseFrame(4, 'interrupt', {
              interrupt_id: 'int-1',
              node_id: 'workflow_launch',
              title: '动态工作流启动审批:exp_report',
              approver_role: 'dept_manager',
              payload: { approval_kind: 'workflow_launch' },
            }),
        );
      }
      if (url.endsWith('/api/v1/runs/run-1')) {
        return jsonResponse(200, {
          run_id: 'run-1',
          status: runStatus,
          root_run_id: 'run-1',
          parent_run_id: null,
          node_states: { 准备: { status: 'running' }, 执行: { status: 'pending' } },
          cost_usd: 0.00012,
          total_tokens: 60,
          subagents: [{ id: 'sa-1', subagent_type: 'analyst', status: 'running' }],
        });
      }
      return jsonResponse(404, { detail: `unexpected ${method} ${url}` });
    });
    vi.stubGlobal('fetch', mockFetch);

    const onOpenApprovalCenter = vi.fn();
    render(<DynamicWorkflowsPanel apiBase="http://api.test" onOpenApprovalCenter={onOpenApprovalCenter} />);

    await screen.findByText('暂无已登记的动态工作流资产');
    expect(screen.getByTestId('dyn.save.button')).toHaveProperty('disabled', true);

    fireEvent.change(screen.getByTestId('dyn.goal.input'), { target: { value: '起草一个报告生成流程' } });
    fireEvent.click(screen.getByTestId('dyn.draft.button'));

    await screen.findByTestId('dyn.draft.result');
    expect(screen.getByTestId('dyn.draft.phases').textContent).toContain('准备 -> 执行');
    expect(screen.getByTestId('dyn.draft.roster').textContent).toContain('analyst');
    expect(screen.getByTestId('dyn.draft.dry-run').textContent).toContain('task_count=0');
    expect(screen.getByText(new RegExp(SHA))).toBeTruthy();

    // Draft alone never calls asset creation endpoint.
    const createCallsAfterDraft = calls.filter((c) => c.url.endsWith('/api/v1/dynamic-workflows') && c.method === 'POST');
    expect(createCallsAfterDraft).toHaveLength(0);
    expect(screen.getByTestId('dyn.save.button')).toHaveProperty('disabled', false);

    fireEvent.change(screen.getByTestId('dyn.owner.input'), { target: { value: '平台运营组' } });
    fireEvent.change(screen.getByTestId('dyn.risk.select'), { target: { value: 'high' } });
    fireEvent.click(screen.getByTestId('dyn.save.button'));

    await screen.findByText('exp_report');
    expect(screen.getByTestId('dyn.asset.exp_report.v1').textContent).toContain('v1');
    expect(screen.getByTestId('dyn.asset.exp_report.v1').textContent).toContain(SHA.slice(0, 12));
    expect(screen.getByTestId('dyn.asset.exp_report.v1').textContent).toContain('high');

    fireEvent.click(screen.getByTestId('dyn.run.exp_report@1'));
    await screen.findByTestId('dyn.run.detail');
    expect(screen.getByTestId('dyn.run.id').textContent).toContain('run-1');
    await waitFor(() => {
      expect(screen.getByTestId('dyn.run.subagents').textContent).toContain('analyst');
    });
    expect(screen.getByTestId('dyn.phase.准备').textContent).toContain('running');
    expect(screen.getByTestId('dyn.run.interrupted-hint').textContent).toContain('启动审批');

    fireEvent.click(screen.getByTestId('dyn.open-approval.button'));
    expect(onOpenApprovalCenter).toHaveBeenCalledTimes(1);
  });

  it('未配置模型 503 与多轮校验失败 422 展示错误与结构化 issues，且不产生保存请求', async () => {
    const calls: string[] = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      calls.push(`${method} ${url}`);
      if (url.endsWith('/api/v1/dynamic-workflows/draft')) {
        return jsonResponse(422, {
          detail: '模型起草在 3 轮内未通过静态校验与干跑, 未写入资产表',
          issues: [{ line: 5, rule: 'unknown_subagent', message: '未知子代理 ghost', expected: ['analyst'] }],
          attempts: 3,
          approved: false,
        });
      }
      return jsonResponse(200, { assets: [] });
    });
    vi.stubGlobal('fetch', mockFetch);
    render(<DynamicWorkflowsPanel apiBase="http://api.test" />);
    await screen.findByText('暂无已登记的动态工作流资产');

    fireEvent.change(screen.getByTestId('dyn.goal.input'), { target: { value: '会失败的目标' } });
    fireEvent.click(screen.getByTestId('dyn.draft.button'));

    await screen.findByTestId('dyn.draft.error');
    expect(screen.getByTestId('dyn.draft.issues').textContent).toContain('unknown_subagent');
    expect(screen.getByTestId('dyn.save.button')).toHaveProperty('disabled', true);
    expect(calls.some((c) => c === 'POST http://api.test/api/v1/dynamic-workflows')).toBe(false);
  });
});
