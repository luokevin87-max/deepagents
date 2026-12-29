import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApprovalCenter } from '../approval-center';

function jsonResponse(body: unknown): Response {
  return { ok: true, status: 200, json: async () => body } as unknown as Response;
}

describe('ApprovalCenter cross-track approval kind labels', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('distinguishes 启动前计划批准 from 运行中工具审批 and lists tool names with key args', async () => {
    const rows = [
      {
        interrupt_id: 'int-launch-1',
        run_id: 'run-dyn-1',
        node_id: 'workflow_launch',
        title: '动态工作流启动审批:demo',
        approver_role: 'dept_manager',
        status: 'pending',
        payload: { approval_kind: 'workflow_launch', phases: ['起草'], roster: ['analyst'] },
        created_at: '2026-12-29T00:00:00Z',
      },
      {
        interrupt_id: 'int-hitl-1',
        run_id: 'run-dyn-1',
        node_id: '起草',
        title: 'sensitive_write',
        approver_role: 'finance_lead',
        status: 'pending',
        payload: {
          approval_kind: 'interrupt',
          is_hitl: true,
          action_requests: [{ name: 'sensitive_write', args: { path: 'reports/out.txt' } }],
        },
        created_at: '2026-12-29T00:01:00Z',
      },
    ];
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ interrupts: rows })));

    render(<ApprovalCenter apiBase="http://api.test" />);
    await waitFor(() => expect(screen.getByTestId('ac.kind.int-launch-1').textContent).toContain('启动前计划批准'));
    expect(screen.getByTestId('ac.kind.int-launch-1').getAttribute('data-approval-kind')).toBe('workflow_launch');
    expect(screen.getByTestId('ac.kind.int-hitl-1').textContent).toContain('运行中工具审批');
    expect(screen.getByTestId('ac.kind.int-hitl-1').getAttribute('data-approval-kind')).toBe('hitl');
    const payloadText = screen.getByTestId('ac.payload.int-hitl-1').textContent ?? '';
    expect(payloadText).toContain('sensitive_write');
    expect(payloadText).toContain('path=reports/out.txt');
  });
});
