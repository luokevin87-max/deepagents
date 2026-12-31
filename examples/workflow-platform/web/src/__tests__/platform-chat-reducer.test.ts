import { describe, expect, it } from 'vitest';
import { parseSseBuffer } from '../platform/api-runtime';
import { initialChatStreamState, reduceChatEvent } from '../platform/chat/chat-events';

describe('platform chat SSE parser and reducer', () => {
  it('parseSseBuffer joins split frames, multi-line data and ignores heartbeat comments', () => {
    const first = ': heartbeat\r\n\r\nid: 1\r\nevent: message.delta\r\ndata: {"text":';
    const p1 = parseSseBuffer(first);
    expect(p1.events).toHaveLength(0);

    const second = `${p1.rest}"你好"}\n\ndata: {"extra":1}\ndata: {"more":2}\n\n`;
    const p2 = parseSseBuffer(second);
    expect(p2.events).toHaveLength(2);
    expect(p2.events[0]).toEqual({ id: '1', event: 'message.delta', data: '{"text":"你好"}' });
    expect(p2.events[1].data).toBe('{"extra":1}\n{"more":2}');
    expect(p2.rest).toBe('');

    const half = parseSseBuffer('id: 9\nevent: run.com');
    expect(half.events).toHaveLength(0);
    const joined = parseSseBuffer(`${half.rest}pleted\ndata: {}\n\n`);
    expect(joined.events[0].id).toBe('9');
    expect(joined.events[0].event).toBe('run.completed');
  });

  it('deduplicates stale or repeated seq and ignores unknown event types', () => {
    let s = initialChatStreamState();
    s = reduceChatEvent(s, { seq: 2, type: 'run.started', data: { run_id: 'r1' } });
    const unchanged = reduceChatEvent(s, { seq: 2, type: 'run.failed', data: { error: '重复包' } });
    expect(unchanged).toBe(s);
    const older = reduceChatEvent(s, { seq: 1, type: 'run.failed', data: { error: '旧包' } });
    expect(older).toBe(s);
    const unknown = reduceChatEvent(s, { seq: 3, type: 'unknown.event', data: {} });
    expect(unknown.lastSeq).toBe(3);
    expect(unknown.status).toBe('running');
  });

  it('never doubles delta + completed text and transitions interrupt/complete states', () => {
    let s = initialChatStreamState();
    s = reduceChatEvent(s, { seq: 1, type: 'run.started', data: { run_id: 'r-1' } });
    s = reduceChatEvent(s, { seq: 2, type: 'message.delta', data: { message_id: 'm1', text: '你好', role: 'main', agent_name: 'main' } });
    s = reduceChatEvent(s, { seq: 3, type: 'message.delta', data: { message_id: 'm1', text: '世界', role: 'main', agent_name: 'main' } });
    expect(s.messages[0].text).toBe('你好世界');
    s = reduceChatEvent(s, { seq: 4, type: 'message.completed', data: { message_id: 'm1', text: '你好世界', role: 'main', agent_name: 'main' } });
    expect(s.messages).toHaveLength(1);
    expect(s.messages[0].text).toBe('你好世界');
    expect(s.messages[0].completed).toBe(true);
    s = reduceChatEvent(s, { seq: 5, type: 'message.delta', data: { message_id: 'm1', text: '迟到增量', role: 'main' } });
    expect(s.messages[0].text).toBe('你好世界');

    s = reduceChatEvent(s, {
      seq: 6,
      type: 'run.interrupted',
      data: { interrupts: [{ id: 'i1', action_requests: [{ name: 't' }], review_configs: [] }] },
    });
    s = reduceChatEvent(s, {
      seq: 7,
      type: 'run.interrupted',
      data: { interrupts: [{ id: 'i1', action_requests: [{ name: 't' }], review_configs: [] }, { id: 'i2', action_requests: [], review_configs: [] }] },
    });
    expect(s.status).toBe('interrupted');
    expect(s.interrupts.map((i) => i.id)).toEqual(['i1', 'i2']);

    s = reduceChatEvent(s, { seq: 8, type: 'run.completed', data: { output_summary_redacted: '完成摘要', total_tokens: 50, cost_usd: 0.0001 } });
    expect(s.status).toBe('succeeded');
    expect(s.outputSummary).toBe('完成摘要');
    expect(s.usage?.total_tokens).toBe(50);

    s = reduceChatEvent(s, { seq: 9, type: 'run.failed', data: { error: '模型失败' } });
    expect(s.status).toBe('failed');
    expect(s.error).toBe('模型失败');
    s = reduceChatEvent(s, { seq: 10, type: 'run.cancelled', data: { reason: '取消' } });
    expect(s.status).toBe('cancelled');
    expect(s.error).toBeNull();
  });

  it('upserts tool and subagent lifecycle cards and memory usage', () => {
    let s = initialChatStreamState();
    s = reduceChatEvent(s, { seq: 1, type: 'tool.started', data: { tool_call_id: 't1', name: 'contract_risk_check', args_redacted: { amount: 1 } } });
    s = reduceChatEvent(s, { seq: 2, type: 'tool.finished', data: { tool_call_id: 't1', name: 'contract_risk_check', status: 'success', summary_redacted: '通过', duration_ms: 12 } });
    expect(s.tools).toHaveLength(1);
    expect(s.tools[0].status).toBe('success');
    expect(s.tools[0].summaryRedacted).toBe('通过');

    s = reduceChatEvent(s, { seq: 3, type: 'subagent.started', data: { subagent_id: 'sub1', name: '研究员', status: 'running' } });
    s = reduceChatEvent(s, { seq: 4, type: 'subagent.finished', data: { subagent_id: 'sub1', name: '研究员', status: 'succeeded', duration_ms: 30 } });
    expect(s.subagents.sub1.status).toBe('succeeded');

    s = reduceChatEvent(s, { seq: 5, type: 'memory.usage', data: { loaded_skills: ['skill-a'], injected_bytes: 100, read_memory_paths: ['/memories/A.md'], total_tokens: 88 } });
    expect(s.usage?.loaded_skills).toEqual(['skill-a']);
    expect(s.usage?.read_memory_paths).toEqual(['/memories/A.md']);
  });
});
