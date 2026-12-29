import { describe, expect, it } from 'vitest';
import {
  ApiRequestError,
  getWorkflowVersion,
  listPublishedModules,
  listWorkflowVersions,
  publishWorkflow,
  startDraftTrialRun,
  startModuleRun,
} from '../api/workflow-api';
import {
  canonicalLogicalJson,
  classifyDraftSaveFailure,
  classifyPublishFailure,
  computeLogicalSha256,
  isLogicalIrEqual,
  mapVersionOptions,
  pinTrialSnapshot,
  sha256HexForText,
  trialRunModeLabel,
} from '../versioning';
import { CONDITION_INVOICE_IR } from '../templates/invoice';
import type { WorkflowIR, WorkflowVersion } from '../types/workflow-ir';

function makeVersion(version: number, sha: string, deprecated = false): WorkflowVersion {
  return {
    workflow_id: 'wf_v',
    version,
    version_label: `v${version}`,
    title: '版本',
    ir_snapshot: CONDITION_INVOICE_IR,
    ir_sha256: sha,
    published_by: 'tester',
    published_at: '2026-12-29T08:30:15+00:00',
    change_note: null,
    deprecated,
  };
}

describe('版本与逻辑 hash 纯函数', () => {
  it('computeLogicalSha256 与标准 SHA-256 向量一致', () => {
    expect(computeLogicalSha256(CONDITION_INVOICE_IR)).toMatch(/^[0-9a-f]{64}$/);
    expect(sha256HexForText('')).toBe('e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855');
    expect(sha256HexForText('abc')).toBe('ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad');
    expect(sha256HexForText('中文测试')).toHaveLength(64);
  });

  it('仅移动 ui 坐标、改 workflow_id/version 或重排节点边数组时逻辑 JSON 与 hash 不变', () => {
    const base = CONDITION_INVOICE_IR;
    const moved: WorkflowIR = structuredClone(base);
    moved.workflow_id = 'another_id';
    (moved as unknown as Record<string, unknown>).version = 'v99';
    moved.ui = { positions: { start: { x: 999, y: 888 } } };
    moved.nodes = [...moved.nodes].reverse();
    moved.edges = [...moved.edges].reverse();
    for (const node of moved.nodes) {
      node.ui = { x: 123 };
    }

    expect(isLogicalIrEqual(base, moved)).toBe(true);
    expect(canonicalLogicalJson(base)).toBe(canonicalLogicalJson(moved));
    expect(computeLogicalSha256(base)).toBe(computeLogicalSha256(moved));

    const branchFlip = structuredClone(base);
    const cond = branchFlip.nodes.find((n) => n.type === 'condition')!;
    const branches = cond.config.branches as Record<string, unknown>[];
    const extra = structuredClone(branches[0]);
    extra.handle = 'low';
    cond.config.branches = [...branches, extra];
    const twoBranchHash = computeLogicalSha256(branchFlip);
    cond.config.branches = [extra, branches[0]];
    expect(computeLogicalSha256(branchFlip)).not.toBe(twoBranchHash);
  });

  it('pinTrialSnapshot 深拷贝不受后续画布编辑影响', () => {
    const ir = structuredClone(CONDITION_INVOICE_IR);
    const snapshot = pinTrialSnapshot(ir);
    const node = ir.nodes.find((n) => n.id === 'verify_invoice')!;
    (node.config.inputs as Record<string, unknown>).amount = { type: 'constant', content: 12345 };
    expect(snapshot.nodes.find((n) => n.id === 'verify_invoice')).not.toEqual(node);
    expect(trialRunModeLabel('draft')).toBe('草稿试运行');
    expect(trialRunModeLabel('published', 2)).toBe('已发布版本 v2');
  });

  it('mapVersionOptions 映射版本标签、发布时间、短 sha 并标注最新未下线版本', () => {
    const options = mapVersionOptions([
      makeVersion(1, '1111222233334444'),
      makeVersion(3, '3333444455556666', true),
      makeVersion(2, '2222333344445555'),
    ]);
    expect(options.map((o) => o.version)).toEqual([3, 2, 1]);
    expect(options[0].isLatest).toBe(false);
    expect(options[0].deprecated).toBe(true);
    expect(options[1].isLatest).toBe(true);
    expect(options[1].label).toContain('v2');
    expect(options[1].label).toContain('最新已发布');
    expect(options[1].label).toContain('22223333');
    expect(options[1].label).toContain('2026-12-29 08:30:15');
  });

  it('乐观锁冲突与权限失败分类返回中文提示', () => {
    const conflict = new ApiRequestError(409, '草稿已被他人修改', {});
    expect(classifyDraftSaveFailure(conflict)).toEqual({
      kind: 'conflict',
      message: '草稿已被他人修改，请刷新合并后再保存',
    });
    expect(classifyPublishFailure(conflict).kind).toBe('conflict');
    const forbidden = new ApiRequestError(403, '无发布权限', {});
    expect(classifyDraftSaveFailure(forbidden).kind).toBe('forbidden');
    expect(classifyPublishFailure(forbidden)).toEqual({
      kind: 'forbidden',
      message: '当前账号无发布权限，无法发布上线',
    });
  });
});

describe('版本与模块 API client', () => {
  it('publishWorkflow 发送 expected_revision/change_note 并透传 409/403 status', async () => {
    const seenBodies: Array<Record<string, unknown>> = [];
    const okFetch = (async (_url: string, init?: RequestInit) => {
      seenBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
      return { ok: true, status: 200, json: async () => makeVersion(1, 'abcd1234') } as unknown as Response;
    }) as unknown as typeof fetch;

    const published = await publishWorkflow('http://x/', 'wf 1', { expectedRevision: 3, changeNote: '上线说明' }, okFetch);
    expect(published.version).toBe(1);
    expect(seenBodies[0]).toEqual({ expected_revision: 3, change_note: '上线说明' });

    const conflictFetch = (async () =>
      ({ ok: false, status: 409, json: async () => ({ detail: 'revision 冲突' }) }) as unknown as Response) as unknown as typeof fetch;
    await expect(publishWorkflow('http://x', 'wf', {}, conflictFetch)).rejects.toMatchObject({
      name: 'ApiRequestError',
      status: 409,
      message: 'revision 冲突',
    });
  });

  it('listWorkflowVersions / getWorkflowVersion / module API 解析 envelope 与参数', async () => {
    const urls: string[] = [];
    const fakeFetch = (async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input);
      urls.push(`${init?.method ?? 'GET'} ${url}`);
      if (url.endsWith('/versions')) {
        return { ok: true, status: 200, json: async () => ({ versions: [makeVersion(2, 'sha2'), makeVersion(1, 'sha1')] }) } as unknown as Response;
      }
      if (url.includes('/versions/')) {
        return { ok: true, status: 200, json: async () => makeVersion(1, 'sha1') } as unknown as Response;
      }
      if (url.endsWith('/api/v1/modules')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ modules: [{ module_id: 'm1', workflow_id: 'm1', title: 'M', version: 1, mode: 'workflow', input_schema: {} }] }),
        } as unknown as Response;
      }
      return { ok: true, status: 200, json: async () => ({ run_id: 'r1', thread_id: 't1', status: 'pending', version: 1 }) } as unknown as Response;
    }) as unknown as typeof fetch;

    const list = await listWorkflowVersions('http://x', 'wf', fakeFetch);
    expect(list.map((v) => v.version)).toEqual([2, 1]);
    const one = await getWorkflowVersion('http://x', 'wf', 'v1', fakeFetch);
    expect(one.version_label).toBe('v1');
    const mods = await listPublishedModules('http://x', fakeFetch);
    expect(mods[0].module_id).toBe('m1');
    await startModuleRun('http://x', 'm1', { amount: 1 }, 2, fakeFetch);
    await startDraftTrialRun('http://x', CONDITION_INVOICE_IR, { amount: 2 }, fakeFetch);
    expect(urls.some((u) => u.includes('/modules/m1/runs'))).toBe(true);
  });
});
