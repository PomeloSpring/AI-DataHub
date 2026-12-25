// 问数 → Studio 的**交接**契约（切换模式时保留问过的问题与生成的图表）。
//
// 锁死六条：
// 1. 切换会新开会话并清空当前消息（会话与 AS-BOT 一一绑定，后端对中途换 bot 恒 409），
//    所以**必须先问**：有内容时点 Studio Tab 弹确认，确认前不得切换；
// 2. 「带入」= 切模式 + 把问题与图表放进输入卡片上方的可编辑块（**不自动发送**：Studio 有写工具）；
// 3. 换行必须保住：单行 <input> 会把换行剥掉，```chart 围栏被压成一行图表就废了 ——
//    所以带入内容不进输入框，发送时与输入框内容拼成同一个问题；
// 4. 「不带入」/ 取消 = 不带入、不切换（取消）或只切换（不带入）；
// 5. 图表原样带：```chart 围栏逐字保留；带入块给出可见的条数/图表数、截断说明与「移除」出口；
// 6. 空会话不打扰（保持既有直接切换），从 Studio 切回问数也不弹（不在本需求范围）。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, cleanup } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() } }))
vi.mock('../../api/client', () => ({
  default: {
    get: vi.fn().mockResolvedValue({ data: [] }),
    post: vi.fn().mockResolvedValue({ data: {} }),
    put: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
}))
// 本用例只关心交接行为，桩掉重型渲染依赖（three.js/mermaid/图表）保持轻量
vi.mock('../../components/chat/Model3DViewer', () => ({ default: () => null }))
vi.mock('../../components/chat/SessionFilesPanel', () => ({ default: () => null }))
vi.mock('../../components/MarkdownWithCharts', () => ({ default: () => null }))
vi.mock('../../components/ChartPicker', () => ({ default: () => null }))
vi.mock('../../components/DashboardChart', () => ({ CHART_TYPES: [], default: () => null }))

import Chat from '../Chat'
import { useChatStore, type ChatAsBot } from '../../stores/chatStore'

const QUERY: ChatAsBot = {
  id: 1, as_bot_key: 'analyst', name: 'analyst', display_name: '数据分析师',
  description: '问数', models: [], is_default: true, available: true, grant_source: 'role',
}
const STUDIO: ChatAsBot = {
  id: 99, as_bot_key: 'studio', name: 'studio', display_name: 'Studio 开发模式',
  description: '系统能力', models: [], is_default: false, available: true, grant_source: 'extra',
  chat_surface: 'studio',
}

const CHART_FENCE = [
  '```chart',
  '{"title":"月度销售额","chart_type":"line","columns":["月份","销售额"],"rows":[["2026-01",120]]}',
  '```',
].join('\n')

const MESSAGES = [
  { role: 'user', content: '近两月销售额' },
  { role: 'assistant', reply: `结论如下。\n${CHART_FENCE}` },
]

const composer = () => document.querySelector('input[data-tour="chat-input"]') as HTMLInputElement
const carriedBox = () => screen.getByLabelText('带入的问数内容（可编辑）') as HTMLTextAreaElement
// Studio 已从助手切换器摘出（它是另一种会话表面），入口在顶栏式按钮上，两面都能切
const studioTab = () => screen.getByRole('button', { name: /Studio/ })
const carryButton = () => screen.getByRole('button', { name: '带入这些内容' })

const setup = (messages: any[], selectedAsBotKey: string | null = 'analyst') => {
  useChatStore.setState({
    asBots: [QUERY, STUDIO], selectedAsBotKey, asBotsLoaded: true,
    messages, currentConvId: null, loading: false, stopping: false,
    // 工作空间留空：避免挂载后 loadAsBots 把注入的候选覆盖成空清单
    selectedWorkspaceId: 0, conversations: [],
  } as any)
  return render(<MemoryRouter><Chat /></MemoryRouter>)
}

describe('问数 → Studio 的交接', () => {
  beforeEach(() => { vi.clearAllMocks() })
  afterEach(() => { cleanup() })

  it('有问数内容时点 Studio：先弹确认，确认前不切换', () => {
    setup(MESSAGES)

    fireEvent.click(studioTab())

    expect(screen.getByText('把当前问数内容带到「Studio 开发模式」？')).toBeInTheDocument()
    expect(screen.getByText(/1 轮问答与 1 张图表/)).toBeInTheDocument()
    // 确认前不得切换（消息还在）
    expect(useChatStore.getState().selectedAsBotKey).toBe('analyst')
    expect(useChatStore.getState().messages).toHaveLength(2)
  })

  it('选「带入这些内容」：切到 Studio，问题与图表围栏原样进带入块（不自动发送）', () => {
    setup(MESSAGES)

    fireEvent.click(studioTab())
    fireEvent.click(carryButton())

    expect(useChatStore.getState().selectedAsBotKey).toBe('studio')
    const carried = carriedBox().value
    expect(carried).toContain('近两月销售额')
    // 图表围栏逐字保留（换行不能被压掉）
    expect(carried).toContain(CHART_FENCE)
    // 可见的条数/图表数 + 移除出口
    expect(screen.getByText(/已带入 1 轮问数内容、1 张图表/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '移除带入内容' })).toBeInTheDocument()
    // 不自动发送：切换只带入，没有任何发送动作（消息区是空的、输入框留给用户写要求）
    expect(useChatStore.getState().messages).toHaveLength(0)
    expect(composer().value).toBe('')
  })

  it('发送时带入内容与输入框内容一并发出，且换行保留', () => {
    const send = vi.fn()
    useChatStore.setState({ sendMessage: send } as any)
    setup(MESSAGES)

    fireEvent.click(studioTab())
    fireEvent.click(carryButton())
    fireEvent.change(composer(), { target: { value: '把它做成看板' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(send).toHaveBeenCalledTimes(1)
    const question = send.mock.calls[0][0] as string
    expect(question).toContain(CHART_FENCE)
    expect(question).toContain('近两月销售额')
    expect(question.trimEnd().endsWith('把它做成看板')).toBe(true)
    // 发出后带入块收掉（不指向已发送的旧文本）
    expect(screen.queryByLabelText('带入的问数内容（可编辑）')).not.toBeInTheDocument()
  })

  it('选「不带入，直接切换」：只切换，不出现带入块', () => {
    setup(MESSAGES)

    fireEvent.click(studioTab())
    fireEvent.click(screen.getByRole('button', { name: '不带入，直接切换' }))

    expect(useChatStore.getState().selectedAsBotKey).toBe('studio')
    expect(composer().value).toBe('')
    expect(screen.queryByLabelText('带入的问数内容（可编辑）')).not.toBeInTheDocument()
  })

  it('取消：什么都不发生', () => {
    setup(MESSAGES)

    fireEvent.click(studioTab())
    fireEvent.click(screen.getByRole('button', { name: '取消' }))

    expect(useChatStore.getState().selectedAsBotKey).toBe('analyst')
    expect(useChatStore.getState().messages).toHaveLength(2)
  })

  it('空会话不打扰：直接切换，不弹确认', () => {
    setup([])

    fireEvent.click(studioTab())

    expect(useChatStore.getState().selectedAsBotKey).toBe('studio')
    expect(screen.queryByText(/把当前问数内容带到/)).not.toBeInTheDocument()
  })

  it('从 Studio 切回问数：不弹交接确认（交接只服务问数 → Studio），但会弹新开会话提醒', () => {
    setup(MESSAGES, 'studio')

    // 同一个入口在 Studio 表面下就是“返回问数”
    fireEvent.click(studioTab())

    expect(screen.queryByText(/把当前问数内容带到/)).not.toBeInTheDocument()
    // 切换仍会新开会话，必须提醒（用户拍板 2026-12-24）
    expect(screen.getByText(/切换会新开一个会话/)).toBeInTheDocument()
    expect(useChatStore.getState().selectedAsBotKey).toBe('studio')

    fireEvent.click(screen.getByRole('button', { name: /切换并新开会话/ }))
    expect(useChatStore.getState().selectedAsBotKey).toBe('analyst')
  })

  it('移除带入内容：带入块消失，输入框里用户写的字不动', () => {
    setup(MESSAGES)

    fireEvent.click(studioTab())
    fireEvent.click(carryButton())
    fireEvent.change(composer(), { target: { value: '我的开发要求' } })
    fireEvent.click(screen.getByRole('button', { name: '移除带入内容' }))

    expect(screen.queryByLabelText('带入的问数内容（可编辑）')).not.toBeInTheDocument()
    expect(composer().value).toBe('我的开发要求')
  })

  it('带入块可编辑：改过的内容才是发出去的内容', () => {
    const send = vi.fn()
    useChatStore.setState({ sendMessage: send } as any)
    setup(MESSAGES)

    fireEvent.click(studioTab())
    fireEvent.click(carryButton())
    fireEvent.change(carriedBox(), { target: { value: '只保留这一句' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(send.mock.calls[0][0]).toBe('只保留这一句')
  })
})
