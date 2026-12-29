import { describe, expect, it } from 'vitest';
import { act, screen } from '@testing-library/react';
import { FlowNodeFormData, isFormModelV2 } from '@flowgram.ai/free-layout-editor';
import type { WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { appNodeRegistries, nodeRegistries } from '../nodes';
import { mountEditor } from './harness';

type Feedback = { path?: string; feedbackText?: string };

function singleNodeJSON(type: string, data: Record<string, unknown>): WorkflowJSON {
  return {
    nodes: [{ id: `${type}-1`, type, meta: { position: { x: 0, y: 0 } }, data }],
    edges: [],
  };
}

async function validateNode(
  registries = nodeRegistries,
  type = 'agent',
  data: Record<string, unknown> = {},
): Promise<{ valid: boolean; feedbacks: Feedback[] }> {
  const { ctx } = mountEditor({
    initialData: singleNodeJSON(type, data),
    registries,
  });
  const node = ctx.document.getNode(`${type}-1`);
  if (!node) {
    throw new Error(`节点 ${type}-1 未加载`);
  }
  const formModel = node.getData(FlowNodeFormData).formModel;
  if (!isFormModelV2(formModel)) {
    throw new Error('表单模型不是 FormModelV2');
  }
  let valid = false;
  let feedbacks: Feedback[] = [];
  await act(async () => {
    feedbacks = (await formModel.validateWithFeedbacks()) as Feedback[];
    valid = await formModel.validate();
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  return { valid, feedbacks };
}

function feedbackTextOf(feedbacks: Feedback[], path: string): string {
  return feedbacks.find((item) => item.path === path)?.feedbackText ?? '';
}

describe('票 17：全部节点类型 formMeta 中文表单与校验', () => {
  it('AI 助手节点：中文模板下拉与补充要求表单，未选模板给出中文校验', async () => {
    const { ctx } = mountEditor({
      initialData: singleNodeJSON('agent', { agent_ref: '', instructions: '' }),
    });
    expect(screen.getByLabelText('AI 助手模板').tagName).toBe('SELECT');
    expect(screen.getByLabelText('补充要求').tagName).toBe('TEXTAREA');
    const node = ctx.document.getNode('agent-1')!;
    const formModel = node.getData(FlowNodeFormData).formModel;
    if (!isFormModelV2(formModel)) {
      throw new Error('表单模型不是 FormModelV2');
    }
    let feedbacks: Feedback[] = [];
    let valid = false;
    await act(async () => {
      feedbacks = (await formModel.validateWithFeedbacks()) as Feedback[];
      valid = await formModel.validate();
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(valid).toBe(false);
    expect(feedbackTextOf(feedbacks, 'agent_ref')).toBe('请选择预注册的 AI 助手模板');
    expect(screen.getByText('请选择预注册的 AI 助手模板')).toBeInTheDocument();

    await act(async () => {
      formModel.setValueIn('agent_ref', 'invoice_extractor');
      valid = await formModel.validate();
    });
    expect(valid).toBe(true);
  });

  it('业务工具节点：未选工具给出中文校验，选中注册工具后通过', async () => {
    const invalid = await validateNode(nodeRegistries, 'tool', { tool_id: '' });
    expect(invalid.valid).toBe(false);
    expect(feedbackTextOf(invalid.feedbacks, 'tool_id')).toBe('请选择已注册的业务工具');
    expect(screen.getByLabelText('业务工具').tagName).toBe('SELECT');

    const valid = await validateNode(nodeRegistries, 'tool', { tool_id: 'invoice_verify' });
    expect(valid.valid).toBe(true);
  });

  it('条件分支节点：无分支或分支无条件行时给出中文校验', async () => {
    const empty = await validateNode(nodeRegistries, 'condition', { branches: [] });
    expect(empty.valid).toBe(false);
    expect(feedbackTextOf(empty.feedbacks, 'branches')).toBe('至少配置一个条件分支');

    const noRows = await validateNode(nodeRegistries, 'condition', {
      branches: [{ handle: 'high', combinator: 'and', conditions: [] }],
    });
    expect(noRows.valid).toBe(false);
    expect(feedbackTextOf(noRows.feedbacks, 'branches')).toBe('每个条件分支至少要配置一行比较条件');

    const ok = await validateNode(nodeRegistries, 'condition', {
      branches: [
        {
          handle: 'high',
          combinator: 'and',
          conditions: [{ left: { type: 'constant', content: 1 }, op: 'gte', right: { type: 'constant', content: 0 } }],
        },
      ],
    });
    expect(ok.valid).toBe(true);
  });

  it('结果汇总与结束节点：赋值字段为空或输出不是对象时给出中文校验', async () => {
    const emptyAssign = await validateNode(nodeRegistries, 'assign', { values: {} });
    expect(emptyAssign.valid).toBe(false);
    expect(feedbackTextOf(emptyAssign.feedbacks, 'values')).toBe('至少要配置一项赋值字段');

    const okAssign = await validateNode(nodeRegistries, 'assign', {
      values: { result: { type: 'constant', content: 'approved' } },
    });
    expect(okAssign.valid).toBe(true);

    const badEnd = await validateNode(nodeRegistries, 'end', { outputs: [] });
    expect(badEnd.valid).toBe(false);
    expect(feedbackTextOf(badEnd.feedbacks, 'outputs')).toBe('最终输出字段必须是对象');

    const okEnd = await validateNode(nodeRegistries, 'end', { outputs: { result: { type: 'constant', content: 'ok' } } });
    expect(okEnd.valid).toBe(true);
  });

  it('审批节点（工作台 registry）：真实字段 approver_role 为空时给出中文校验', async () => {
    const invalid = await validateNode(appNodeRegistries, 'approval', { approver_role: '', title: '财务审批' });
    expect(invalid.valid).toBe(false);
    expect(feedbackTextOf(invalid.feedbacks, 'approver_role')).toBe('审批角色不能为空');

    const valid = await validateNode(appNodeRegistries, 'approval', { approver_role: 'finance_lead', title: '财务审批' });
    expect(valid.valid).toBe(true);
  });
});
