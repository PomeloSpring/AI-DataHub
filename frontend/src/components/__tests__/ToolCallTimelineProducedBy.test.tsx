/**
 * 委派归属徽标（计划 §6）：主 AS-BOT 仍是会话归属者，徽标只回答"这段是谁干的"。
 *
 * 两个方向都要锁：
 * - 有 produced_by 必须渲染出来（漏了就把外援的产出现在主助手一个人身上）；
 * - 没有时不得渲染空徽标（每条主线程步骤都挂一个空气泡 = 噪声，也会让人误以为委派坏了）。
 */
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import ToolCallTimeline from '../ToolCallTimeline';
import type { ToolCall } from '../../stores/chatStore';

const SQL_STEP: ToolCall = {
  step: 1, tool_call_id: 't1', tool: 'mcp__datahub_query__execute_sql',
} as ToolCall;

describe('ToolCallTimeline — produced_by 徽标', () => {
  it('委派产生的步骤带业务名徽标', () => {
    render(<ToolCallTimeline toolCalls={[{ ...SQL_STEP, produced_by: '运维分析助手' } as ToolCall]} />);
    const badgeNode = screen.getByText('运维分析助手');
    expect(badgeNode).toBeInTheDocument();
    // 悬停要给出"这段由「X」协调产生"的完整语义（截断显示不吞信息）
    expect(badgeNode.getAttribute('title')).toContain('运维分析助手');
  });

  it('主线程自己的步骤不挂徽标', () => {
    render(<ToolCallTimeline toolCalls={[SQL_STEP]} />);
    expect(document.querySelector('.bg-violet-500\\/10')).toBeNull();
  });
});
