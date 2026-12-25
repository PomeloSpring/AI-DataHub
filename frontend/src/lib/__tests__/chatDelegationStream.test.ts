/**
 * 委派的前端呈现（计划 §6）：子任务进度复用**既有** progress 事件、工具步骤带归属徽标。
 *
 * 三条边界：
 * 1. 后端不新造 SSE 事件类型 → 前端也不新判据，`stage: 'delegation'` 走原时间线；
 * 2. `produced_by` 只在带得动的时候挂（旧服务端没给 = 键不存在，而不是空串）；
 * 3. done 的委派清单区分「没记账」与「本轮真的没委派」（与 scenes_used 同一口径）。
 */
import { describe, it, expect } from 'vitest';
import { applyStreamEvent, createStreamAccumulator, finalizeAssistantMessage } from '@/lib/chatStream';
import type { ChatMessage } from '../../stores/chatStore';

const last = (over: Partial<ChatMessage> = {}): ChatMessage => ({
  role: 'assistant', content: '', tool_calls: [], progressStages: [], ...over,
} as ChatMessage);

describe('progress — 委派生命周期', () => {
  it('delegation 阶段进时间线并顶到 loadingStep（不新增事件类型）', () => {
    const acc = createStreamAccumulator({ text: '', thinking: '' });
    const effect = applyStreamEvent('progress',
      { stage: 'delegation', message: '正在请「运维分析助手」协助…' }, last(), acc);
    expect(effect.top?.loadingStep).toBe('正在请「运维分析助手」协助…');
    const msg = effect.message!;
    expect(msg.activeStage).toBe('delegation');
    expect(msg.progressStages?.[0].message).toContain('运维分析助手');
  });

  it('多条子任务消息按到达顺序累积，不互相覆盖', () => {
    let cur = last();
    const acc = createStreamAccumulator({ text: '', thinking: '' });
    for (const m of ['正在请「运维分析助手」协助…', '「运维分析助手」已完成协助']) {
      cur = applyStreamEvent('progress', { stage: 'delegation', message: m }, cur, acc).message!;
    }
    expect(cur.progressStages?.map(s => s.stage)).toEqual(['delegation', 'delegation']);
    expect(cur.progressStages).toHaveLength(2);
  });
});

describe('tool_start — 归属徽标', () => {
  it('带 produced_by 的步骤保留展示名（徽标据此渲染）', () => {
    const acc = createStreamAccumulator({ text: '', thinking: '' });
    const msg = applyStreamEvent('tool_start',
      { tool_call_id: 't1', tool: 'mcp__datahub_query__execute_sql', produced_by: '运维分析助手' },
      last(), acc).message!;
    expect(msg.tool_calls?.[0].produced_by).toBe('运维分析助手');
  });

  it('没有归属时不写空键（否则每条主线程步骤都挂一个空徽标）', () => {
    const acc = createStreamAccumulator({ text: '', thinking: '' });
    const msg = applyStreamEvent('tool_start', { tool_call_id: 't1', tool: 'x' }, last(), acc).message!;
    expect('produced_by' in (msg.tool_calls?.[0] || {})).toBe(false);
  });
});

describe('finalizeAssistantMessage — done 的委派事实', () => {
  const fin = (doneData: any) => finalizeAssistantMessage({
    doneData, existing: last(), acc: createStreamAccumulator({ text: '结论', thinking: '' }),
    question: 'q', elapsed: 1000,
  }).message;

  it('delegations / agents_rejected 原样落消息', () => {
    const msg = fin({
      reply: '结论', delegations: [{ agent_key: 'ops', display_name: '运维分析助手', status: 'completed' }],
      agents_rejected: [{ key: 'fin', display_name: '财务分析助手', reason: '未授权' }],
    });
    expect(msg.delegations).toHaveLength(1);
    expect(msg.agents_rejected?.[0].reason).toBe('未授权');
  });

  it('旧服务端不带这两个键 = undefined（没记账），带空数组 = 本轮真没委派', () => {
    expect(fin({ reply: '结论' }).delegations).toBeUndefined();
    expect(fin({ reply: '结论', delegations: [] }).delegations).toEqual([]);
  });
});
