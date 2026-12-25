/**
 * 用户气泡上「本轮点名的智能体」留痕契约。
 *
 * 用户要求：`/` 选了销售之后，**发出去的那条对话里至少要看得见我点了这个目标**。
 * 输入框上方的 chip 发送即清空，不落在这条消息上就只剩模型答案，用户无从核对
 * “我请了销售协助”到底有没有发生（与场景/技能 chip 同一口径）。
 *
 * 同时锁 `ui-resource-display` 规范：显示必须用业务名，拿不到也给可读标注，
 * 不得把 `sales2` 这种内部 key 当名称渲染。
 */
import { describe, it, expect, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import ChatMessageItem from '../ChatMessageItem'
import { useChatStore, type ChatMessage } from '../../../stores/chatStore'

const msg = (extra: Partial<ChatMessage>): ChatMessage => ({
  role: 'user',
  content: '最近的问题单有哪些',
  agents: ['sales2'],
  ...extra,
})

const slash = {
  skills: [], tasks: [], commands: [],
  agents: [{ key: 'sales2', display_name: '销售', description: '' }],
}

describe('ChatMessageItem — 点名智能体的留痕 chip', () => {
  beforeEach(() => {
    useChatStore.setState({ asBots: [] })
  })

  it('显示业务名而不是裸 key', () => {
    render(<ChatMessageItem msg={msg({})} idx={0} slashOptions={slash} />)
    expect(screen.getByText('销售')).toBeInTheDocument()
    expect(screen.queryByText('sales2')).toBeNull()
    // key 只作为排查用的次要信息（title）
    expect(screen.getByTitle('sales2')).toBeInTheDocument()
  })

  it('slash-options 未加载时回落 AS-BOT 清单取名字', () => {
    useChatStore.setState({
      asBots: [{ as_bot_key: 'sales2', name: 'sales2', display_name: '销售助手' } as never],
    })
    render(<ChatMessageItem msg={msg({})} idx={0} slashOptions={null} />)
    expect(screen.getByText('销售助手')).toBeInTheDocument()
    expect(screen.queryByText('sales2')).toBeNull()
  })

  it('两处都拿不到名字时给可读标注，不回退裸 key', () => {
    render(<ChatMessageItem msg={msg({})} idx={0} slashOptions={{ skills: [], tasks: [], commands: [] }} />)
    expect(screen.getByText(/已点名的智能体/)).toBeInTheDocument()
    expect(screen.queryByText('sales2')).toBeNull()
  })

  it('没点名智能体时不出该 chip（历史消息外观零变化）', () => {
    const { container } = render(<ChatMessageItem msg={msg({ agents: undefined })} idx={0} slashOptions={slash} />)
    expect(container.textContent).not.toMatch(/已点名的智能体/)
  })
})
