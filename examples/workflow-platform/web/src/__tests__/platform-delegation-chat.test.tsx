import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { initialChatStreamState, reduceChatEvent, type ChatStreamState, type ReducerStreamEvent } from '../platform/chat/chat-events';
import { MessageList } from '../platform/chat/message-list';
import { SubagentDelegationBlock } from '../platform/chat/subagent-delegation-block';
import { ToolCallCard } from '../platform/chat/tool-call-card';

function reduceAll(events: ReducerStreamEvent[]): ChatStreamState {
  return events.reduce((acc, ev) => reduceChatEvent(acc, ev), initialChatStreamState());
}

describe('对话工作台子代理委派可视化归并', () => {
  it('成员流式段落归入成员卡，主管回复留在主气泡，工具卡标明归属', () => {
    const state = reduceAll([
      { seq: 1, type: 'run.started', data: { run_id: 'r1', thread_id: 'th1', agent_id: 'sup', agent_version: 0 } },
      { seq: 2, type: 'message.delta', data: { text: '主管开始委派', role: 'main', agent_name: 'sup', message_id: 'main-1' } },
      { seq: 3, type: 'subagent.started', data: { subagent_id: 'tools:abc', name: 'researcher', status: 'running' } },
      { seq: 4, type: 'message.delta', data: { text: '子代理过程一 ', role: 'subagent', agent_name: 'researcher', message_id: 'sub-1' } },
      { seq: 5, type: 'message.delta', data: { text: '子代理过程二', role: 'subagent', agent_name: 'researcher', message_id: 'sub-1' } },
      { seq: 6, type: 'tool.started', data: { tool_call_id: 'tc-sub-1', name: 'contract_risk_check', args_redacted: {} } },
      { seq: 7, type: 'subagent.finished', data: { subagent_id: 'tools:abc', name: 'researcher', status: 'succeeded', duration_ms: 123.4 } },
      { seq: 8, type: 'message.completed', data: { text: '主管最终汇总回复', role: 'main', agent_name: 'sup', message_id: 'main-2' } },
      { seq: 9, type: 'run.completed', data: { output_summary_redacted: '主管最终汇总回复', total_tokens: 128, cost_usd: 0.002, duration_ms: 220 } },
      { seq: 10, type: 'tool.started', data: { tool_call_id: 'tc-main-1', name: 'expense_policy_check', args_redacted: {} } },
    ]);

    expect(state.subagents['tools:abc']).toMatchObject({ name: 'researcher', status: 'succeeded', durationMs: 123.4 });
    expect(state.usage?.total_tokens).toBe(128);

    const { container } = render(
      <div data-testid="pa.chat.messages">
        <MessageList messages={state.messages} />
        <SubagentDelegationBlock subagents={state.subagents} messages={state.messages} />
      </div>,
    );

    const card = screen.getByTestId('pa.chat.subagent.tools:abc');
    expect(card.textContent).toContain('researcher');
    expect(card.textContent).toContain('已完成');
    expect(card.textContent).toContain('123 ms');
    expect(card.getAttribute('data-status')).toBe('succeeded');

    const msgsArea = screen.getByTestId('pa.chat.subagent-msgs.tools:abc');
    expect(msgsArea.textContent).toContain('子代理过程一');
    expect(msgsArea.textContent).toContain('子代理过程二');

    // Subagent segments never render as main bubbles with pa.chat.msg.* testids.
    expect(screen.queryByTestId('pa.chat.msg.sub-1')).toBeNull();
    expect(screen.getByTestId('pa.chat.msg.main-2').textContent).toContain('主管最终汇总回复');
    expect(container.querySelectorAll('[data-testid^="pa.chat.msg."]').length).toBe(2); // main-1 + main-2

    render(<ToolCallCard tool={state.tools.find((t) => t.toolCallId === 'tc-sub-1')!} />);
    const subTool = screen.getByTestId('pa.chat.tool.tc-sub-1');
    expect(subTool.textContent).toContain('contract_risk_check');
    expect(subTool.textContent).toContain('researcher');
  });

  it('成员工具运行中归属推断与主管工具兜底标签', () => {
    const state = reduceAll([
      { type: 'subagent.started', data: { subagent_id: 's1', name: 'worker_a', status: 'running' } },
      { type: 'tool.started', data: { tool_call_id: 't_a', name: 'tool_in_sub', args_redacted: {} } },
      { type: 'subagent.finished', data: { subagent_id: 's1', name: 'worker_a', status: 'succeeded', duration_ms: 30 } },
      { type: 'tool.started', data: { tool_call_id: 't_m', name: 'tool_in_main', args_redacted: {} } },
    ]);
    const subTool = state.tools.find((t) => t.toolCallId === 't_a')!;
    const mainTool = state.tools.find((t) => t.toolCallId === 't_m')!;
    render(
      <div>
        <ToolCallCard tool={subTool} />
        <ToolCallCard tool={mainTool} />
      </div>,
    );
    expect(screen.getByTestId('pa.chat.tool.t_a').textContent).toContain('worker_a');
    expect(screen.getByTestId('pa.chat.tool.t_m').textContent).toContain('主管');
  });

  it('run.failed 将运行中子代理标失败并渲染失败徽标，run.cancelled 标取消', () => {
    const failed = reduceAll([
      { type: 'subagent.started', data: { subagent_id: 's_fail', name: 'researcher', status: 'running' } },
      { type: 'run.failed', data: { error: '预算超限', error_code: 'BUDGET' } },
    ]);
    expect(failed.subagents.s_fail.status).toBe('failed');
    render(<SubagentDelegationBlock subagents={failed.subagents} messages={failed.messages} />);
    const card = screen.getByTestId('pa.chat.subagent.s_fail');
    expect(card.getAttribute('data-status')).toBe('failed');
    expect(card.className).toContain('pa-dlg-sub-failed');
    expect(card.textContent).toContain('失败');

    const cancelled = reduceAll([
      { type: 'subagent.started', data: { subagent_id: 's_c', name: 'worker_b', status: 'running' } },
      { type: 'run.cancelled', data: { reason: '用户主动取消' } },
    ]);
    expect(cancelled.subagents.s_c.status).toBe('cancelled');
  });

  it('运行中成员卡显示委派中动画点与耗时进行中，新一轮 run.started 清理上轮成员临时段落', () => {
    const running = reduceAll([
      { seq: 1, type: 'run.started', data: { run_id: 'r1' } },
      { seq: 2, type: 'message.delta', data: { text: '上轮用户回复', role: 'main', agent_name: 'sup', message_id: 'm1' } },
      { seq: 3, type: 'subagent.started', data: { subagent_id: 's_run', name: 'researcher', status: 'running' } },
      { seq: 4, type: 'message.delta', data: { text: '上轮成员中间输出', role: 'subagent', agent_name: 'researcher', message_id: 'sm1' } },
    ]);
    render(<SubagentDelegationBlock subagents={running.subagents} messages={running.messages} />);
    const card = screen.getByTestId('pa.chat.subagent.s_run');
    expect(card.textContent).toContain('委派中');
    expect(card.textContent).toContain('进行中');
    expect(card.querySelector('.pa-dlg-sub-dot-running')).not.toBeNull();

    const nextTurn = reduceChatEvent(running, { seq: 5, type: 'run.started', data: { run_id: 'r2' } });
    expect(nextTurn.subagents).toEqual({});
    expect(nextTurn.messages.some((m) => m.role === 'subagent')).toBe(false);
    expect(nextTurn.messages.some((m) => m.id === 'm1')).toBe(true);
  });

  it('同一成员两次调用按 subagent_id 分卡且工具归属来自后端 agent_name', () => {
    const state = reduceAll([
      { seq: 1, type: 'run.started', data: { run_id: 'r2', thread_id: 'th2', agent_id: 'sup', agent_version: 0 } },
      { seq: 2, type: 'subagent.started', data: { subagent_id: 's_call_1', name: 'researcher', status: 'running' } },
      { seq: 3, type: 'message.delta', data: { text: '第一次过程', role: 'subagent', agent_name: 'researcher', message_id: 'sub-a', subagent_id: 's_call_1' } },
      { seq: 4, type: 'tool.started', data: { tool_call_id: 'tc-a', name: 'tool_a', args_redacted: {}, agent_name: 'researcher', subagent_id: 's_call_1' } },
      { seq: 5, type: 'subagent.finished', data: { subagent_id: 's_call_1', name: 'researcher', status: 'succeeded', duration_ms: 20 } },
      { seq: 6, type: 'tool.started', data: { tool_call_id: 'tc-main', name: 'expense_policy_check', args_redacted: {}, agent_name: 'main' } },
      { seq: 7, type: 'subagent.started', data: { subagent_id: 's_call_2', name: 'researcher', status: 'running' } },
      { seq: 8, type: 'message.completed', data: { text: '第二次过程', role: 'subagent', agent_name: 'researcher', message_id: 'sub-b', subagent_id: 's_call_2' } },
      { seq: 9, type: 'subagent.finished', data: { subagent_id: 's_call_2', name: 'researcher', status: 'succeeded', duration_ms: 30 } },
      { seq: 10, type: 'message.completed', data: { text: '主管最终汇总', role: 'main', agent_name: 'sup', message_id: 'main-x' } },
    ]);
    render(
      <div data-testid="pa.chat.messages">
        <MessageList messages={state.messages.filter((m) => m.role !== 'subagent')} />
        <SubagentDelegationBlock subagents={state.subagents} messages={state.messages} />
      </div>,
    );
    const firstCard = screen.getByTestId('pa.chat.subagent.s_call_1');
    const secondCard = screen.getByTestId('pa.chat.subagent.s_call_2');
    expect(firstCard.textContent).toContain('第一次过程');
    expect(firstCard.textContent).not.toContain('第二次过程');
    expect(secondCard.textContent).toContain('第二次过程');
    expect(secondCard.textContent).not.toContain('第一次过程');
    const mainTool = state.tools.find((t) => t.toolCallId === 'tc-main')!;
    const subTool = state.tools.find((t) => t.toolCallId === 'tc-a')!;
    expect(mainTool.agentName).toBe('main');
    expect(subTool.agentName).toBe('researcher');
    expect(subTool.subagentId).toBe('s_call_1');
    render(<ToolCallCard tool={mainTool} />);
    expect(screen.getByTestId('pa.chat.tool.tc-main').textContent).toContain('主管');
    expect(screen.getByTestId('pa.chat.tool.tc-main').textContent).not.toContain('researcher');
  });

  it('run.interrupted 将运行中子代理标记为 interrupted 并保留已结束状态', () => {
    const interrupted = reduceAll([
      { type: 'run.started', data: { run_id: 'r3' } },
      { type: 'subagent.started', data: { subagent_id: 's_done', name: 'worker_done', status: 'running' } },
      { type: 'subagent.finished', data: { subagent_id: 's_done', name: 'worker_done', status: 'succeeded', duration_ms: 10 } },
      { type: 'subagent.started', data: { subagent_id: 's_live', name: 'worker_live', status: 'running' } },
      { type: 'run.interrupted', data: { interrupts: [{ id: 'i1', action_requests: [], review_configs: [] }] } },
    ]);
    expect(interrupted.status).toBe('interrupted');
    expect(interrupted.subagents.s_done.status).toBe('succeeded');
    expect(interrupted.subagents.s_live.status).toBe('interrupted');
  });
});
