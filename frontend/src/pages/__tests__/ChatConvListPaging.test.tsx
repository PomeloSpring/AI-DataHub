// 会话历史滚动加载的页面接线契约：列表底部给「加载更多」入口，滚到底自动续载，
// 到底后不再显示死开关；到底计数沉在列表底边，只在滚动时浮现（静止不占位）。
//
// 首屏「只取最近 20 条」的请求口径锁在 stores/__tests__/chatStore.test.ts；这里锁渲染与续载。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, act } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import Chat from '../Chat'
import { useChatStore, CONV_PAGE_SIZE } from '../../stores/chatStore'
import { useChatModeStore } from '../../stores/chatModeStore'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() } }))

vi.mock('../../api/client', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn().mockResolvedValue({ data: {} }),
    put: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
}))
import client from '../../api/client'
const mockClient = vi.mocked(client)

vi.mock('../../components/chat/Model3DViewer', () => ({ default: () => null }))
vi.mock('../../components/chat/SessionFilesPanel', () => ({ default: () => null }))
vi.mock('../../components/MarkdownWithCharts', () => ({ default: () => null }))
vi.mock('../../components/ChartPicker', () => ({ default: () => null }))
vi.mock('../../components/DashboardChart', () => ({ CHART_TYPES: [], default: () => null }))

const conv = (id: number) => ({
  id, title: `会话${id}`, datasource_id: 0, created_at: '', updated_at: '',
})

/** 续载请求的参数（首屏请求不在本用例触发，页面的列表加载只在带 URL 工作空间时跑）。 */
const listRequests = () => mockClient.get.mock.calls
  .filter(c => c[0] === '/chat/conversations')
  .map(c => (c[1] as any)?.params)

describe('会话历史滚动加载', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    // 模式作用域归零：模式切换会重拉首屏，本用例只锁续载（首屏请求不在这里触发）
    useChatModeStore.setState({ studioMode: false, asBotKey: '', capability: '' })
    // 续载固定回第二页 [3,4] 且到底
    mockClient.get.mockImplementation((url: string) => {
      if (url === '/chat/conversations') {
        return Promise.resolve({
          data: { items: [conv(3), conv(4)], total: 4, limit: CONV_PAGE_SIZE, offset: 2, has_more: false },
        })
      }
      return Promise.resolve({ data: [] })
    })
    // 首屏状态：已加载前 2 条，服务端还有更多
    useChatStore.setState({
      selectedWorkspaceId: 7, currentConvId: null, messages: [], loading: false,
      conversations: [conv(1), conv(2)], conversationError: null,
      convTotal: 4, convHasMore: true, convNextOffset: 2, loadingMoreConversations: false,
    })
  })

  afterEach(() => cleanup())

  const renderChat = () => render(<MemoryRouter><Chat /></MemoryRouter>)

  const viewportOf = () => screen.getByLabelText('会话列表')
    .querySelector('[data-radix-scroll-area-viewport]') as HTMLElement

  it('有下一页时给「加载更多」入口，且不提前渲染未加载的会话', () => {
    renderChat()
    expect(screen.getByText('会话1')).toBeInTheDocument()
    expect(screen.queryByText('会话3')).toBeNull()
    expect(screen.getByRole('button', { name: '加载更多会话' })).toBeInTheDocument()
  })

  it('点「加载更多」把下一页接到尾部，到底后不再显示死开关并报实数', async () => {
    renderChat()
    fireEvent.click(screen.getByRole('button', { name: '加载更多会话' }))

    await waitFor(() => expect(screen.getByText('会话4')).toBeInTheDocument())
    expect(listRequests()[0]).toEqual({ workspace_id: 7, exclude_studio_surface: true, limit: CONV_PAGE_SIZE, offset: 2 })
    // 到底：按钮消失（不给点了没反应的死开关），计数如实报出已加载 / 总数
    expect(screen.queryByRole('button', { name: '加载更多会话' })).toBeNull()
    // 计数沉在滚动区之外（不跟会话一起滚走），静止时不显示——显示时机见下一条用例
    const counter = screen.getByText('已加载 4 / 共 4 个会话')
    expect(viewportOf().contains(counter)).toBe(false)
    expect(counter).toHaveAttribute('aria-hidden', 'true')
  })

  it('到底计数只在滚动时浮现：静止不显示，滚动时出现，停手 1.5s 后隐去', () => {
    vi.useFakeTimers()
    try {
      useChatStore.setState({
        conversations: [conv(1), conv(2), conv(3), conv(4)],
        convTotal: 4, convHasMore: false, convNextOffset: 4,
      })
      renderChat()
      const viewport = viewportOf()
      const counter = () => screen.getByText('已加载 4 / 共 4 个会话')

      // 静止：不显示（视觉 opacity-0 + 读屏 aria-hidden）
      expect(counter()).toHaveAttribute('aria-hidden', 'true')
      expect(counter().className).toContain('opacity-0')

      fireEvent.scroll(viewport)
      expect(counter()).toHaveAttribute('aria-hidden', 'false')
      expect(counter().className).toContain('opacity-100')

      act(() => { vi.advanceTimersByTime(1500) })
      expect(counter()).toHaveAttribute('aria-hidden', 'true')
    } finally {
      vi.useRealTimers()
    }
  })

  it('滚到底自动续载（不必点按钮）', async () => {
    renderChat()
    const viewport = viewportOf()
    expect(viewport).toBeTruthy()

    fireEvent.scroll(viewport)

    await waitFor(() => expect(screen.getByText('会话3')).toBeInTheDocument())
    expect(listRequests()[0]).toEqual({ workspace_id: 7, exclude_studio_surface: true, limit: CONV_PAGE_SIZE, offset: 2 })
  })
})
