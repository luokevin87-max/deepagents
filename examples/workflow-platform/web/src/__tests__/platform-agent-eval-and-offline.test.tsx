import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentSpec, AgentSummary } from '../platform/types';
import { AgentForm } from '../platform/agents/agent-form';
import { statusBadgeLabel } from '../platform/agents/agent-badges';
import { AgentListPage } from '../platform/agents/agent-list-page';

const BASE_SPEC: AgentSpec = {
  agent_id: 'agent_eval_ui',
  title: '已有评测结果',
  model: 'offline-demo',
  system_prompt: '初始提示词',
  eval_status: { result: 'passed', at: '2026-12-30T08:00:00Z', source: 'internal-eval' },
};

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('agent form and list edge contracts', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('AgentForm strips eval_status from save payload so form round-trip never triggers 400', async () => {
    const savedPayloads: AgentSpec[] = [];
    const onSave = vi.fn(async (spec: AgentSpec) => {
      savedPayloads.push(spec);
      return { agent_id: spec.agent_id, revision: 2, spec, spec_sha256: 'x' };
    });
    render(
      <AgentForm
        mode="edit"
        initialSpec={BASE_SPEC}
        expectedRevision={1}
        onSave={onSave}
      />,
    );
    fireEvent.change(screen.getByTestId('pa.agent.field.title'), { target: { value: '修改后的名称' } });
    fireEvent.click(screen.getByTestId('pa.agent.save-draft'));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(savedPayloads[0].title).toBe('修改后的名称');
    expect('eval_status' in savedPayloads[0]).toBe(false);
  });

  it('status labels and list filters cover offline versions and drafts alongside published versions', async () => {
    expect(statusBadgeLabel('offline')).toBe('已下线');
    expect(statusBadgeLabel('production')).toBe('生产');
    expect(statusBadgeLabel('draft')).toBe('草稿');

    const summaries: AgentSummary[] = [
      { agent_id: 'a_off', title: '已下线助手', status: 'offline', model: 'offline-demo', latest_version: 1 },
      {
        agent_id: 'a_mix',
        title: '发布且带草稿助手',
        status: 'production',
        model: 'offline-demo',
        latest_version: 2,
        draft_revision: 5,
      },
      { agent_id: 'a_draft', title: '纯草稿助手', status: 'draft', model: 'offline-demo', draft_revision: 1 },
    ];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/agents')) {
          return jsonResponse({ agents: summaries });
        }
        return jsonResponse({}, 200);
      }),
    );

    render(
      <AgentListPage
        authFetch={globalThis.fetch}
        permissions={['edit']}
        onOpenAgent={() => undefined}
      />,
    );
    await screen.findByText('已下线助手');
    expect(document.querySelector('.pa-status-offline')?.textContent).toBe('已下线');

    fireEvent.change(screen.getByTestId('pa.agents.filter-status'), { target: { value: 'offline' } });
    await waitFor(() => {
      expect(screen.getByText('已下线助手')).toBeInTheDocument();
      expect(screen.queryByText('发布且带草稿助手')).not.toBeInTheDocument();
    });

    fireEvent.change(screen.getByTestId('pa.agents.filter-status'), { target: { value: 'draft' } });
    await waitFor(() => {
      expect(screen.getByText('纯草稿助手')).toBeInTheDocument();
      expect(screen.getByText('发布且带草稿助手')).toBeInTheDocument();
      expect(screen.queryByText('已下线助手')).not.toBeInTheDocument();
    });
  });
});
