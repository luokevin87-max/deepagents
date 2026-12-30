import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WorkflowDesignerPanel } from '../workflow-designer/workflow-designer-panel';
import { useWorkflowDesignerController } from '../workflow-designer/use-workflow-designer-controller';

describe('WorkflowDesignerPanel 独立嵌入拆分', () => {
  beforeEach(() => {
    window.history.replaceState({}, '', '/');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('自带 controller 且不渲染旧三标签顶栏', () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('offline unit test');
      }),
    );
    render(<WorkflowDesignerPanel />);
    expect(screen.getByTestId('wf.designer.view')).toBeTruthy();
    expect(screen.queryByTestId('wf.view-tab.designer')).toBeNull();
    expect(screen.queryByTestId('wf.view-tab.approval-center')).toBeNull();
    expect(screen.getByTestId('wf.run.button')).toBeTruthy();
    expect(screen.getByTestId('wf.publish.button')).toBeTruthy();
    expect(screen.getByTestId('wf.publish.button').parentElement?.className).toContain('wf-toolbar-publish-group');
  });

  it('外部 demoPresets prop 变化即时生效', () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline'); }));
    const { rerender } = render(<WorkflowDesignerPanel demoPresets={false} />);
    const templateSelect = screen.getByTestId('wf.template.select') as HTMLSelectElement;
    expect(Array.from(templateSelect.querySelectorAll('option')).some((o) => o.value === 'invoice_approval')).toBe(false);
    rerender(<WorkflowDesignerPanel demoPresets={true} />);
    expect(Array.from(templateSelect.querySelectorAll('option')).some((o) => o.value === 'invoice_approval')).toBe(true);
  });

  it('controller 保留时 Panel 重挂载不把陈旧画布写回最新 IR', async () => {
    const savedBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.includes('/draft')) {
        savedBodies.push(body as Record<string, unknown>);
        return new Response(JSON.stringify({ workflow_id: 'generic_approval', revision: 1, draft_ir: body.draft_ir }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    }));

    function Harness({ visible }: { visible: boolean }) {
      const controller = useWorkflowDesignerController({});
      return visible ? <WorkflowDesignerPanel controller={controller} /> : null;
    }

    const { rerender } = render(<Harness visible={true} />);
    const initialNodes = screen.getByTestId('wf.inspector.node-select').querySelectorAll('option').length;
    fireEvent.click(screen.getByTestId('wf.palette.add.tool'));
    expect(screen.getByTestId('wf.inspector.node-select').querySelectorAll('option').length).toBe(initialNodes + 1);

    rerender(<Harness visible={false} />);
    expect(screen.queryByTestId('wf.designer.view')).toBeNull();
    rerender(<Harness visible={true} />);
    await act(async () => {
      fireEvent.click(screen.getByTestId('wf.draft.save'));
    });
    await waitFor(() => expect(savedBodies.length).toBe(1));
    const savedIr = savedBodies[0].draft_ir as { nodes: unknown[] };
    expect(savedIr.nodes.length).toBe(initialNodes + 1);
  });
});
