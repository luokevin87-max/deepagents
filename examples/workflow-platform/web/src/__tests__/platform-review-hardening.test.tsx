import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentSpec } from '../platform/types';
import { AgentForm } from '../platform/agents/agent-form';
import { AgentDraftBindingsPanel } from '../platform/agents/agent-bindings-editor';
import { SkillEditor } from '../platform/tools-skills/skill-editor';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const SPEC: AgentSpec = {
  agent_id: 'agent_hard_1',
  title: '初始标题',
  model: 'offline-demo',
  system_prompt: '初始提示词',
  tools: [],
  skills: [],
};

describe('review hardening: skill rename and bindings/form state safety', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('skill editor refuses renaming into SKILL.md or an existing filename without losing content', async () => {
    const { container } = render(
      <SkillEditor skill={null} resetToken={0} canEdit onSaved={() => undefined} />,
    );
    // Add ref.md and other.md
    fireEvent.change(screen.getByTestId('pa.skill.file.new-name'), { target: { value: 'ref.md' } });
    fireEvent.click(screen.getByTestId('pa.skill.file.add'));
    fireEvent.change(screen.getByTestId('pa.skill.file.new-name'), { target: { value: 'other.md' } });
    fireEvent.click(screen.getByTestId('pa.skill.file.add'));

    // Set SKILL.md distinctive content
    const skillRootSpan = container.querySelector('.pa-skill-root-name');
    expect(skillRootSpan).not.toBeNull();
    fireEvent.click(skillRootSpan as Element);
    const editor = screen.getByTestId('pa.skill.content.editor') as HTMLTextAreaElement;
    fireEvent.change(editor, { target: { value: 'SKILL-ORIGINAL-CONTENT' } });

    // Select ref.md and attempt to rename it to SKILL.md
    const refNameInput = screen.getByTestId('pa.skill.file.name.ref.md') as HTMLInputElement;
    fireEvent.click(refNameInput);
    fireEvent.change(refNameInput, { target: { value: 'SKILL.md' } });
    expect((screen.getByTestId('pa.skill.file.name.ref.md') as HTMLInputElement).value).toBe('ref.md');
    expect(screen.getByTestId('pa.skill.local-hint').textContent).toContain('保留原文件名');

    // Attempt duplicate rename to other.md
    fireEvent.change(screen.getByTestId('pa.skill.file.name.ref.md'), { target: { value: 'other.md' } });
    expect((screen.getByTestId('pa.skill.file.name.ref.md') as HTMLInputElement).value).toBe('ref.md');

    // Switch to SKILL.md and confirm content was not overwritten
    fireEvent.click(container.querySelector('.pa-skill-root-name') as Element);
    expect((screen.getByTestId('pa.skill.content.editor') as HTMLTextAreaElement).value).toBe('SKILL-ORIGINAL-CONTENT');
    expect(container.textContent).not.toContain('丢失');
  });

  it('AgentDraftBindingsPanel saves pins onto freshest server spec and revision', async () => {
    const putBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes('/api/v1/agent-tools')) return jsonResponse({ tools: [] });
        if (url.includes('/api/v1/agent-skills')) return jsonResponse({ skills: [] });
        if (url.includes('/draft') && (!init?.method || init.method === 'GET')) {
          return jsonResponse({
            agent_id: 'agent_hard_1',
            revision: 7,
            spec_sha256: 'abc',
            spec: { ...SPEC, title: '服务端最新标题', description: '别人刚保存的描述' },
          });
        }
        if (url.includes('/draft') && init?.method === 'PUT') {
          putBodies.push(JSON.parse(String(init.body)));
          return jsonResponse({ agent_id: 'agent_hard_1', revision: 8, spec_sha256: 'def', spec: putBodies[0].spec });
        }
        return jsonResponse({});
      }),
    );

    render(
      <AgentDraftBindingsPanel
        agentId="agent_hard_1"
        initialSpec={SPEC}
        revision={5}
        hasDraft
        readonly={false}
        onSaved={() => undefined}
      />,
    );
    fireEvent.click(screen.getByTestId('pa.agent.bindings.save'));
    await waitFor(() => expect(putBodies.length).toBe(1));
    expect(putBodies[0].expected_revision).toBe(7);
    const sentSpec = putBodies[0].spec as AgentSpec;
    expect(sentSpec.title).toBe('服务端最新标题');
    expect(sentSpec.description).toBe('别人刚保存的描述');
  });

  it('AgentForm keeps unsaved base field edits when initialSpec pins update, and syncs pins', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/api/v1/agent-tools')) {
          return jsonResponse({
            tools: [{ tool_id: 't_new', version: 1, kind: 'http', origin: 'http', name: '新工具', input_schema: { type: 'object', properties: {} }, spec: {} }],
          });
        }
        return jsonResponse({ skills: [] });
      }),
    );
    const onSave = vi.fn(async () => null);
    const { rerender } = render(<AgentForm mode="edit" initialSpec={SPEC} onSave={onSave} />);
    fireEvent.change(screen.getByTestId('pa.agent.field.title'), { target: { value: '用户未保存的新标题' } });

    rerender(
      <AgentForm
        mode="edit"
        initialSpec={{ ...SPEC, tools: [{ tool_id: 't_new', tool_version: 1 }] }}
        onSave={onSave}
      />,
    );
    await waitFor(() => {
      expect((screen.getByTestId('pa.bindings.tool.t_new') as HTMLInputElement).checked).toBe(true);
    });
    expect((screen.getByTestId('pa.agent.field.title') as HTMLInputElement).value).toBe('用户未保存的新标题');
  });
});
