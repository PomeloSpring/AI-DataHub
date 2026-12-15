/**
 * 系统事件提示条（`role='system'`）的渲染契约。
 *
 * 用户拍板“审批结果不要做为用户输入”：审批结果回灌曾被渲染成**右侧蓝色用户气泡**
 * （内含完整 JSON 预览），用户会以为是自己发的。系统事件必须渲染成居中的系统提示条：
 * 没有用户头像、没有用户气泡、也没有消息操作行。
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import ChatMessageItem from '../ChatMessageItem'
import type { ChatMessage } from '../../../stores/chatStore'

describe('ChatMessageItem — 系统事件提示条', () => {
  const msg: ChatMessage = {
    role: 'system',
    content: 'SQL 审批已通过并执行完成（返回 12 行）',
  }

  it('渲染成居中系统提示条，不渲染成用户气泡', () => {
    const { container } = render(<ChatMessageItem msg={msg} idx={0} />)
    expect(screen.getByText(/SQL 审批已通过并执行完成/)).toBeInTheDocument()
    // 用户气泡的底色类不得出现（那是“用户说的话”的视觉标记）
    expect(container.querySelector('.bg-primary')).toBeNull()
    // 也不得右靠成用户消息
    expect(container.firstElementChild?.className).toContain('justify-center')
    expect(container.firstElementChild?.className).not.toContain('flex-row-reverse')
  })

  it('不带消息操作行与助手头像', () => {
    render(<ChatMessageItem msg={msg} idx={0} renderActions={() => <span>操作行</span>} />)
    expect(screen.queryByText('操作行')).toBeNull()
  })
})
