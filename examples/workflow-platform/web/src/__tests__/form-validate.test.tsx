import { describe, expect, it } from 'vitest';
import { act, screen } from '@testing-library/react';
import {
  FlowNodeFormData,
  isFormModelV2,
} from '@flowgram.ai/free-layout-editor';
import type { FormModelV2 } from '@flowgram.ai/free-layout-editor';
import { mountEditor } from './harness';

/** 校验 feedback 类型（FormModelV2.validateWithFeedbacks 的返回项）。 */
type NodeFormFeedback = Awaited<ReturnType<FormModelV2['validateWithFeedbacks']>>[number];

const invalidJSON = {
  nodes: [
    {
      id: 'approval-1',
      type: 'approval',
      meta: { position: { x: 0, y: 0 } },
      data: { role: '', comment: '' },
    },
  ],
  edges: [],
};

describe('Day-0 报告1：中文表单校验（数据与渲染分离）', () => {
  it('formMeta.render 用原生 select/input 渲染中文表单', () => {
    mountEditor({ initialData: invalidJSON });
    expect(screen.getByLabelText('审批角色').tagName).toBe('SELECT');
    expect(screen.getByLabelText('审批意见').tagName).toBe('INPUT');
  });

  it('非法值校验产生中文 feedback，改为合法值后通过', async () => {
    const { ctx } = mountEditor({ initialData: invalidJSON });
    const node = ctx.document.getNode('approval-1');
    if (!node) {
      throw new Error('节点 approval-1 未加载');
    }
    const formModel = node.getData(FlowNodeFormData).formModel;
    expect(isFormModelV2(formModel)).toBe(true);
    if (!isFormModelV2(formModel)) {
      return;
    }

    let badFeedbacks: NodeFormFeedback[] = [];
    let badValid = false;
    await act(async () => {
      badFeedbacks = await formModel.validateWithFeedbacks();
      badValid = await formModel.validate();
      // FlowGram 的 Tracker 用 setTimeout 调度 ReactiveState 刷新，
      // 等一个宏任务让 Field 组件把错误渲染进 DOM。
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(badValid).toBe(false);
    const roleFeedback = badFeedbacks.find((feedback) => feedback.path === 'role');
    expect(roleFeedback?.feedbackText).toBe('审批角色不能为空');

    // 校验失败后错误文案渲染到 DOM（原生表单控件 + 校验数据分离）
    expect(screen.getByText('审批角色不能为空')).toBeInTheDocument();

    let goodFeedbacks: NodeFormFeedback[] = [];
    let goodValid = false;
    await act(async () => {
      formModel.setValueIn('role', 'manager');
      goodFeedbacks = await formModel.validateWithFeedbacks();
      goodValid = await formModel.validate();
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(goodValid).toBe(true);
    const roleAfterFix = goodFeedbacks.find((feedback) => feedback.path === 'role');
    expect(roleAfterFix?.feedbackText ?? '').not.toContain('审批角色不能为空');
    expect(screen.queryByText('审批角色不能为空')).not.toBeInTheDocument();
  });
});
