import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { CONDITION_INVOICE_IR } from '../templates/invoice';
import type { WorkflowIR, WorkflowVersion } from '../types/workflow-ir';

interface RecordedRequest {
  method: string;
  url: string;
  body?: Record<string, unknown>;
}

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as unknown as Response;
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

function sseFrame(seq: number, type: string, data: Record<string, unknown>): string {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, run_id: 'run-pin-1', ts: '2026-12-29T00:00:00Z', type, data })}\n\n`;
}

interface ServerState {
  revision: number;
  draftIr: WorkflowIR;
  versions: WorkflowVersion[];
  denySave?: boolean;
  denyPublish?: boolean;
  invalidDraft?: boolean;
}

function setupServerMock(initialRevision = 1) {
  const state: ServerState = {
    revision: initialRevision,
    draftIr: structuredClone(CONDITION_INVOICE_IR),
    versions: [],
  };
  const requests: RecordedRequest[] = [];

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
    requests.push({ method, url, body });

    if (url.includes('/api/v1/interrupts?')) {
      return jsonResponse({ interrupts: [] });
    }
    if (method === 'GET' && url.endsWith('/draft')) {
      return jsonResponse({
        workflow_id: state.draftIr.workflow_id,
        title: state.draftIr.title,
        draft_ir: structuredClone(state.draftIr),
        revision: state.revision,
      });
    }
    if (method === 'PUT' && url.endsWith('/draft')) {
      if (state.denySave) {
        return jsonResponse({ detail: '无保存草稿权限 (缺少 edit 权限)' }, 403);
      }
      const expected = body?.expected_revision as number | undefined;
      if (expected !== undefined && expected !== state.revision) {
        return jsonResponse({ detail: `草稿已被他人修改 (当前 revision=${state.revision}, 期望 ${expected})` }, 409);
      }
      state.revision += 1;
      state.draftIr = structuredClone(body?.draft_ir as WorkflowIR);
      return jsonResponse({
        workflow_id: state.draftIr.workflow_id,
        title: state.draftIr.title,
        draft_ir: state.draftIr,
        revision: state.revision,
      });
    }
    if (method === 'POST' && url.endsWith('/validate')) {
      const valid = !state.invalidDraft;
      return jsonResponse({
        valid,
        ir_sha256: 'f'.repeat(64),
        issues: valid
          ? []
          : [
              {
                code: 'required_input_unbound',
                severity: 'error',
                node_id: 'summary',
                field_path: 'values.amount',
                message_zh: '【金额分级】输入参数未绑定',
                suggestion_zh: '请选择上游金额变量',
              },
            ],
      });
    }
    if (method === 'GET' && url.includes('/versions/')) {
      const num = Number(url.split('/versions/')[1]);
      const found = state.versions.find((v) => v.version === num);
      return found ? jsonResponse(found) : jsonResponse({ detail: '版本不存在' }, 404);
    }
    if (method === 'GET' && url.endsWith('/versions')) {
      return jsonResponse({ workflow_id: state.draftIr.workflow_id, versions: state.versions, latest_version: state.versions[0]?.version ?? null });
    }
    if (method === 'POST' && url.endsWith('/publish')) {
      if (state.denyPublish) {
        return jsonResponse({ detail: '无发布权限 (缺少 publish 权限)' }, 403);
      }
      const expected = body?.expected_revision as number | undefined;
      if (expected !== undefined && expected !== state.revision) {
        return jsonResponse({ detail: '草稿已被他人修改, 请刷新合并后再发布' }, 409);
      }
      const nextVersion = state.versions.reduce((max, v) => Math.max(max, v.version), 0) + 1;
      const irSnapshot = structuredClone(state.draftIr);
      const version: WorkflowVersion = {
        workflow_id: state.draftIr.workflow_id,
        version: nextVersion,
        version_label: `v${nextVersion}`,
        title: state.draftIr.title,
        ir_snapshot: irSnapshot,
        ir_sha256: `sha256_${nextVersion}_${'0'.repeat(56)}`.slice(0, 64).padEnd(64, 'a'),
        published_by: 'local-user',
        published_at: '2026-12-29T10:20:30+00:00',
        change_note: (body?.change_note as string) ?? null,
        deprecated: false,
      };
      state.versions = [version, ...state.versions];
      return jsonResponse(version);
    }
    return jsonResponse({ detail: `unexpected ${method} ${url}` }, 500);
  });

  // Override run response cleanly (store run bodies and return run handle for POST, SSE on GET /stream).
  const wrappedFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    if (url.endsWith('/runs') && method === 'POST') {
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
      requests.push({ method, url, body });
      return jsonResponse({ run_id: 'run-pin-1', thread_id: 'thread-pin-1', status: 'pending', mode: 'draft' });
    }
    if (url.endsWith('/stream')) {
      requests.push({ method, url });
      const frames =
        sseFrame(1, 'run.started', { workflow_id: CONDITION_INVOICE_IR.workflow_id }) +
        sseFrame(2, 'run.completed', { output: { branch: 'default' } });
      return mockSseStream(frames);
    }
    return fetchMock(input, init);
  });

  vi.stubGlobal('fetch', wrappedFetch);
  return { state, requests };
}

describe('票 16：顶栏草稿乐观锁、检查报告弹窗、发布不可变版本与试运行快照', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('B6：保存带 expected_revision，409 弹出冲突提示与加载最新草稿，不静默覆盖', async () => {
    const { state, requests } = setupServerMock(2);
    render(<App initialDemoPresets />);

    // Load server draft revision 2 so local tab knows expected_revision.
    fireEvent.click(screen.getByTestId('wf.draft.load'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.status')).toHaveTextContent('revision 2'));

    // Another tab saves externally -> server revision becomes 3.
    state.revision = 3;
    state.draftIr = { ...structuredClone(CONDITION_INVOICE_IR), title: '他人修改的草稿标题' };

    fireEvent.click(screen.getByTestId('wf.draft.save'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.conflict')).toBeInTheDocument());
    expect(screen.getByTestId('wf.draft.status')).toHaveTextContent('草稿已被他人修改，请刷新合并后再保存');

    const putBodies = requests.filter((r) => r.method === 'PUT' && r.url.endsWith('/draft')).map((r) => r.body!);
    expect(putBodies[0].expected_revision).toBe(2);

    // Reload latest draft action recovers without overwriting others' changes.
    fireEvent.click(screen.getByTestId('wf.draft.reload-latest'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.status')).toHaveTextContent('revision 3'));
    expect(screen.queryByTestId('wf.draft.conflict')).not.toBeInTheDocument();
    expect(document.querySelector('.wf-toolbar-title')).toHaveTextContent('他人修改的草稿标题');
  });

  it('无编辑权限保存返回 403 中文提示', async () => {
    const { state } = setupServerMock(1);
    state.denySave = true;
    render(<App initialDemoPresets />);
    fireEvent.click(screen.getByTestId('wf.draft.save'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.status')).toHaveTextContent('无编辑权限'));
  });

  it('检查流程弹窗展示 valid 与中文问题，点击条目联动选中右侧节点', async () => {
    const { state } = setupServerMock(1);
    state.invalidDraft = true;
    render(<App initialDemoPresets />);
    fireEvent.click(screen.getByTestId('wf.validate.button'));
    await waitFor(() => expect(screen.getByTestId('wf.validate.modal')).toBeInTheDocument());
    expect(screen.getByTestId('wf.validate.modal.summary')).toHaveAttribute('data-valid', 'false');
    expect(screen.getByTestId('wf.validate.modal.issue.0')).toHaveTextContent('【金额分级】输入参数未绑定');

    fireEvent.click(screen.getByTestId('wf.validate.modal.issue.0'));
    await waitFor(() => expect(screen.queryByTestId('wf.validate.modal')).not.toBeInTheDocument());
    expect(screen.getByTestId('wf.inspector.node-select')).toHaveValue('summary');
    expect(screen.getByTestId('wf.validation.panel')).toHaveTextContent('【金额分级】输入参数未绑定');
  });

  it('发布上线与试运行样式/位置区分，确认弹窗含 revision/sha/note，成功后更新版本下拉框并支持只读预览', async () => {
    setupServerMock(1);
    render(<App initialDemoPresets />);

    // R8: trial run is blue primary; publish is separate green button in its own group.
    const trialBtn = screen.getByTestId('wf.run.button');
    const publishBtn = screen.getByTestId('wf.publish.button');
    expect(trialBtn).toHaveClass('wf-btn-primary');
    expect(trialBtn).not.toHaveClass('wf-btn-publish');
    expect(publishBtn).toHaveClass('wf-btn-publish');
    expect(publishBtn.parentElement).toHaveClass('wf-toolbar-publish-group');
    expect(trialBtn.parentElement).not.toBe(publishBtn.parentElement);

    // Load draft revision 1, edit amount to 777 and save -> revision 2.
    fireEvent.click(screen.getByTestId('wf.draft.load'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.revision')).toHaveTextContent('revision 1'));
    fireEvent.change(screen.getByTestId('wf.mapping.mode.verify_invoice.amount'), { target: { value: 'constant' } });
    fireEvent.change(screen.getByTestId('wf.mapping.value.verify_invoice.amount'), { target: { value: '777' } });
    fireEvent.click(screen.getByTestId('wf.draft.save'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.revision')).toHaveTextContent('revision 2'));

    fireEvent.click(publishBtn);
    await waitFor(() => expect(screen.getByTestId('wf.publish.modal')).toBeInTheDocument());
    expect(screen.getByTestId('wf.publish.revision')).toHaveTextContent('revision：2');
    expect(screen.getByTestId('wf.publish.sha').querySelector('code')?.textContent).toHaveLength(64);
    expect(screen.getByTestId('wf.publish.tip')).toHaveTextContent('不可变版本');

    fireEvent.change(screen.getByTestId('wf.publish.note-input'), { target: { value: '首个上线版本' } });
    fireEvent.click(screen.getByTestId('wf.publish.confirm'));

    await waitFor(() => expect(screen.getByTestId('wf.publish.result')).toHaveTextContent('发布成功：不可变版本 v1'));
    expect(screen.getByTestId('wf.publish.result')).toHaveTextContent('ir_sha256:');
    const select = screen.getByTestId('wf.version.select') as HTMLSelectElement;
    await waitFor(() => expect(Array.from(select.options).some((o) => o.textContent?.includes('最新已发布'))).toBe(true));
    expect(Array.from(select.options).some((o) => o.textContent?.includes('v1'))).toBe(true);

    // Make an unsaved local canvas edit (888) after publishing v1 (which holds 777).
    fireEvent.change(screen.getByTestId('wf.mapping.value.verify_invoice.amount'), { target: { value: '888' } });
    expect((screen.getByTestId('wf.mapping.value.verify_invoice.amount') as HTMLInputElement).value).toBe('888');

    // Select v1 in dropdown -> read-only preview shows published v1 IR (777) and disables inputs.
    fireEvent.change(select, { target: { value: '1' } });
    await waitFor(() => expect(screen.getByTestId('wf.version.preview-banner')).toBeInTheDocument());
    expect(screen.getByTestId('wf.version.preview-banner')).toHaveTextContent('只读预览已发布版本 v1');
    const previewInput = screen.getByTestId('wf.mapping.value.verify_invoice.amount') as HTMLInputElement;
    expect(previewInput.value).toBe('777');
    expect(previewInput).toBeDisabled();

    // Returning to current draft restores the unsaved draft (888), never overwrites it with v1.
    fireEvent.click(screen.getByTestId('wf.version.back-to-draft'));
    await waitFor(() => expect(screen.queryByTestId('wf.version.preview-banner')).not.toBeInTheDocument());
    expect((screen.getByTestId('wf.mapping.value.verify_invoice.amount') as HTMLInputElement).value).toBe('888');
  });

  it('发布遇到 403 与 409 分别给出中文提示且不关闭弹窗', async () => {
    const { state } = setupServerMock(1);
    render(<App initialDemoPresets />);

    fireEvent.click(screen.getByTestId('wf.draft.load'));
    await waitFor(() => expect(screen.getByTestId('wf.draft.revision')).toHaveTextContent('revision 1'));

    state.denyPublish = true;
    fireEvent.click(screen.getByTestId('wf.publish.button'));
    fireEvent.click(screen.getByTestId('wf.publish.confirm'));
    await waitFor(() => expect(screen.getByTestId('wf.publish.error')).toHaveTextContent('当前账号无发布权限，无法发布上线'));
    expect(screen.getByTestId('wf.publish.modal')).toBeInTheDocument();

    state.denyPublish = false;
    state.revision = 2; // external edit invalidates expected_revision 1
    fireEvent.click(screen.getByTestId('wf.publish.confirm'));
    await waitFor(() => expect(screen.getByTestId('wf.publish.conflict')).toBeInTheDocument());
    expect(screen.getByTestId('wf.publish.error')).toHaveTextContent('草稿已被他人修改，请刷新合并后再发布');
  });

  it('试运行使用发起时深拷贝快照并标识草稿试运行', async () => {
    const { requests } = setupServerMock(1);
    render(<App initialDemoPresets />);

    fireEvent.change(screen.getByTestId('wf.mapping.mode.verify_invoice.amount'), { target: { value: 'constant' } });
    fireEvent.change(screen.getByTestId('wf.mapping.value.verify_invoice.amount'), { target: { value: '321' } });

    await act(async () => {
      fireEvent.click(screen.getByTestId('wf.run.button'));
    });
    await waitFor(() => expect(screen.getByTestId('wf.run.mode-badge')).toHaveTextContent('草稿试运行'));

    const runPost = requests.find((r) => r.method === 'POST' && r.url.endsWith('/runs'));
    expect(runPost?.body?.mode).toBe('draft');
    const irSnapshot = runPost?.body?.ir as WorkflowIR;
    const verifyNode = irSnapshot.nodes.find((n) => n.id === 'verify_invoice')!;
    expect((verifyNode.config.inputs as Record<string, unknown>).amount).toEqual({ type: 'constant', content: 321 });

    // Subsequent canvas edits happen on live state, never mutate already-submitted snapshot.
    fireEvent.change(screen.getByTestId('wf.mapping.value.verify_invoice.amount'), { target: { value: '999' } });
    expect((verifyNode.config.inputs as Record<string, unknown>).amount).toEqual({ type: 'constant', content: 321 });
  });
});
