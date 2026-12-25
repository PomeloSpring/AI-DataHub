// 对话历史「隐藏 / 展开」的页面级契约（query 与 studio 两套口径各记各的）。
//
// 锁四件事（用户口径：query 和 studio 模式的对话历史都要能收起与展开）：
// 1. 默认展开；点「收起对话历史」后左侧面板让位，页头出现「展开对话历史」入口；
// 2. **收起只是 CSS hidden，不得卸载 DOM** —— 会话列表的滚动监听与分页续载都绑在同一个
//    DOM 上，卸载就等于回到第一页 + 丢滚动位置（历史缺陷的复发点）；
// 3. 页头入口能重新展开，且偏好同步清零；
// 4. 两个模式的折叠偏好**各存各的键**：Studio 收起不能把 Query 的入口也收掉，反之亦然。
import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import Chat from '../Chat'
import { useChatStore, type ChatAsBot } from '../../stores/chatStore'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() } }))

vi.mock('../../api/client', () => ({
  default: {
    get: vi.fn(async () => ({ data: [] })),
    post: vi.fn().mockResolvedValue({ data: {} }),
    put: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
}))

vi.mock('../../components/chat/Model3DViewer', () => ({ default: () => null }))
vi.mock('../../components/chat/SessionFilesPanel', () => ({ default: () => null }))
vi.mock('../../components/MarkdownWithCharts', () => ({ default: () => null }))
vi.mock('../../components/ChartPicker', () => ({ default: () => null }))
vi.mock('../../components/DashboardChart', () => ({ CHART_TYPES: [], default: () => null }))

const QUERY: ChatAsBot = {
  id: 1, as_bot_key: 'analyst', name: 'analyst', display_name: '数据分析师',
  description: '问数', models: [], is_default: true, available: true, grant_source: 'role',
}
const STUDIO: ChatAsBot = {
  id: 99, as_bot_key: 'studio', name: 'studio', display_name: 'Studio 开发模式',
  description: '系统能力', models: [], is_default: false, available: true, grant_source: 'extra',
  chat_surface: 'studio',
}

const conv = (id: number) => ({ id, title: `会话${id}`, datasource_id: 0, created_at: '', updated_at: '' })

const KEY_QUERY = 'chat.convCollapsed.query'
const KEY_STUDIO = 'chat.convCollapsed.studio'

const setup = (selectedAsBotKey: string) => {
  useChatStore.setState({
    asBots: [QUERY, STUDIO], selectedAsBotKey, asBotsLoaded: true,
    messages: [], currentConvId: null, loading: false, stopping: false,
    selectedWorkspaceId: 0, conversations: [conv(1), conv(2)], conversationError: null,
  } as any)
  return render(<MemoryRouter><Chat /></MemoryRouter>)
}

/** jsdom 不算布局：折叠态唯一可靠信号是面板不再带桌面占位类（`md:flex`）。 */
const panel = () => screen.getByLabelText('会话列表')
const isExpanded = () => panel().className.includes('md:flex')
const collapseBtn = () => screen.getByRole('button', { name: '收起对话历史' })
const expandBtn = () => screen.getByRole('button', { name: '展开对话历史' })
/** Studio 会话表面入口（已从助手切换器摘出）：在问数与 Studio 之间来回切 */
const studioToggle = () => screen.getByRole('button', { name: /Studio/ })

describe('对话历史收起 / 展开', () => {
  beforeAll(() => { Element.prototype.scrollIntoView = vi.fn() })

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
  })

  afterEach(() => { cleanup() })

  it('默认展开：面板占位，页头只有移动端入口（没有「展开对话历史」）', () => {
    setup('analyst')

    expect(isExpanded()).toBe(true)
    expect(screen.getByRole('button', { name: '打开会话列表' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '展开对话历史' })).not.toBeInTheDocument()
  })

  it('收起：面板让位但 DOM 仍在（不卸载），页头出「展开对话历史」，偏好落库', () => {
    setup('analyst')
    fireEvent.click(collapseBtn())

    expect(isExpanded()).toBe(false)
    // 关键：不卸载 —— 滚动位置与已续载的分页都还在
    expect(screen.getByText('会话1')).toBeInTheDocument()
    expect(screen.getByText('会话2')).toBeInTheDocument()
    expect(expandBtn()).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '打开会话列表' })).not.toBeInTheDocument()
    expect(localStorage.getItem(KEY_QUERY)).toBe('1')
  })

  it('页头入口可重新展开，偏好同步清零', () => {
    setup('analyst')
    fireEvent.click(collapseBtn())
    fireEvent.click(expandBtn())

    expect(isExpanded()).toBe(true)
    expect(localStorage.getItem(KEY_QUERY)).toBe('0')
  })

  it('两个模式各记各的：Studio 收起不影响 Query，切回 Studio 仍是收起', async () => {
    setup('studio')
    fireEvent.click(collapseBtn())
    expect(localStorage.getItem(KEY_STUDIO)).toBe('1')
    expect(localStorage.getItem(KEY_QUERY)).toBeNull()

    // Studio 已从切换器摘出：同一个顶栏式入口在两面之间来回切
    fireEvent.click(studioToggle())
    await waitFor(() => expect(isExpanded()).toBe(true))

    fireEvent.click(studioToggle())
    await waitFor(() => expect(isExpanded()).toBe(false))
    // 偏好没被另一模式覆盖
    expect(localStorage.getItem(KEY_STUDIO)).toBe('1')
  })

  // 桌面端重叠缺陷的复发点：折叠分支一度是空字符串（没有任何 md 覆盖），
  // 于是基础类 `absolute inset-y-0 left-0 z-30 flex` 在 md 下直接生效 ——
  // 列表变成浮层盖在主区上（顶栏“新建对话”压标题、输入框与列表叠字）。
  it('折叠态在桌面端必须显式 md:hidden：不得只靠“没有 md:flex”', () => {
    localStorage.setItem(KEY_QUERY, '1')
    setup('analyst')

    expect(panel().className).toContain('md:hidden')
  })

  it('展开过抽屉再切到折叠偏好的模式：列表不得退化成 absolute 浮层', async () => {
    localStorage.setItem(KEY_QUERY, '1')
    localStorage.setItem(KEY_STUDIO, '1')
    setup('analyst')

    // 折叠态下的页头入口同时把移动端抽屉置为打开（setConversationsOpen(true)）
    fireEvent.click(expandBtn())
    expect(isExpanded()).toBe(true)

    // 切到 Studio：折叠偏好生效。切模式必须把抽屉态一起收掉，
    // 否则 absolute 浮层会直接盖在主区上。
    fireEvent.click(studioToggle())
    await waitFor(() => expect(isExpanded()).toBe(false))

    expect(panel().className).not.toContain('absolute')
    expect(panel().className).toContain('md:hidden')
  })
})
