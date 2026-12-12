// Query / Studio 双模式的 **UI 区分** 契约（切换器 + 模式徽标 + 整页强调色 + 输入提示）。
//
// 锁死四条：
// 1. 只有存在**额外授权**（grant_source === 'extra'）的 AS-BOT 时才渲染切换器与模式徽标 ——
//    单模式用户页面外观零变化（没有第二种模式的人，不该挂一枚"当前模式"标签）。
// 2. 问数 Tab 文案固定走 page.modeQuery（= Query）；旧的 modeQuest 已退役，不得回潮。
// 3. 切换即换模式：徽标 / 输入框 placeholder / 欢迎语副标题 / 页面强调色同走一个判定（extraMode），
//    不得各写各的条件（否则会出现"Tab 切了、页面还是旧模式观感"的半截状态）。
// 4. 配色不写死裸 hex：问数走主题主色，额外授权走琥珀。
// 5. Studio 模式整页换 Studio 外壳（IDEA 式厚重感，不只顶栏一条色带）：临时覆盖表面主题，
//    **不改用户保存的主题**，离开本页/切回 Query 即恢复；覆盖收在 themeStore.applyTheme 唯一入口。
// 6. 覆盖**不得落 persist**（否则刷新一次就把用户的主题永久顶掉）；
//    图表主题包 / 明暗判定必须读生效主题，不能停在用户保存的主题上（页面暗、图表浅的割裂）。
// 7. 切模式即换会话历史作用域：Studio 只列当前额外授权 AS-BOT 的会话，问数列其余的；
//    作用域没变（挂载、离开再回来）不得多打一次列表请求。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import Chat from '../Chat'
import { useChatStore, type ChatAsBot } from '../../stores/chatStore'
import { applyTheme, effectiveTheme, setThemeOverride, useThemeStore } from '../../stores/themeStore'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() } }))

vi.mock('../../api/client', () => ({
  default: {
    get: vi.fn().mockResolvedValue({ data: [] }),
    post: vi.fn().mockResolvedValue({ data: {} }),
    put: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
}))
import client from '../../api/client'
const mockClient = vi.mocked(client)

// 本用例只关心模式区分，桩掉重型渲染依赖（three.js/mermaid/图表）保持轻量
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
}

/** 顶部模式色带：只有额外授权模式才铺（问数模式不渲染） */
const accentStrip = () => document.querySelector('.from-amber-500')
const modeBadge = (kind: 'query' | 'extra') => document.querySelector(`[data-chat-mode="${kind}"]`)

const setup = (asBots: ChatAsBot[], selectedAsBotKey: string | null) => {
  useChatStore.setState({
    asBots, selectedAsBotKey, asBotsLoaded: true,
    messages: [], currentConvId: null, loading: false, stopping: false,
    // 工作空间留空：避免挂载后 loadAsBots 把注入的候选覆盖成空清单
    selectedWorkspaceId: 0, conversations: [],
  } as any)
  return render(<MemoryRouter><Chat /></MemoryRouter>)
}

describe('Query / Studio 模式切换的 UI 区分', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    // 主题定死为亮色：暗色覆盖的断言不能靠 persist/默认值碰运气
    useThemeStore.setState({ theme: 'light', isDark: false })
    setThemeOverride(null)
    applyTheme('light')
  })
  afterEach(() => { cleanup(); setThemeOverride(null) })

  it('有额外授权：渲染 Query + Studio 两个 Tab，问数态徽标与提示走问数口径', () => {
    setup([QUERY, STUDIO], 'analyst')

    const tabs = screen.getAllByRole('tab')
    expect(tabs.map(t => t.textContent)).toEqual(['Query', 'Studio 开发模式'])
    expect(tabs[0]).toHaveAttribute('aria-selected', 'true')
    expect(tabs[1]).toHaveAttribute('aria-selected', 'false')

    expect(modeBadge('query')).toBeTruthy()
    expect(accentStrip()).toBeNull()
    expect(screen.getByPlaceholderText('输入你的数据查询问题…')).toBeInTheDocument()
  })

  it('切到 Studio：徽标 / placeholder / 欢迎语 / 强调色一起换成 Studio 口径', () => {
    setup([QUERY, STUDIO], 'analyst')

    fireEvent.click(screen.getByRole('tab', { name: /Studio/ }))

    expect(useChatStore.getState().selectedAsBotKey).toBe('studio')
    expect(modeBadge('extra')).toBeTruthy()
    expect(modeBadge('query')).toBeNull()
    expect(accentStrip()).toBeTruthy()
    expect(screen.getByPlaceholderText('输入你要交给「Studio 开发模式」的任务…')).toBeInTheDocument()
    expect(screen.getByText(/当前为「Studio 开发模式」模式/)).toBeInTheDocument()
  })

  it('没有额外授权：不渲染切换器、模式徽标与色带（单模式用户零变化）', () => {
    setup([QUERY], 'analyst')

    expect(screen.queryByRole('tablist')).not.toBeInTheDocument()
    expect(document.querySelector('[data-chat-mode]')).toBeNull()
    expect(accentStrip()).toBeNull()
  })

  it('Studio 模式整页换 Studio 外壳：临时覆盖表面主题，离开本页即恢复且不改用户保存的主题', () => {
    const { unmount } = setup([QUERY, STUDIO], 'studio')

    // 覆盖生效：<html> 挂上 .studio（IDEA 式厚重外壳），不再挂用户的主题类
    expect(document.documentElement.classList.contains('light')).toBe(false)
    expect(document.documentElement.classList.contains('studio')).toBe(true)
    expect(effectiveTheme()).toBe('studio')
    // 用户保存的主题没被动过（顶栏主题切换器与 persist 都是原值）
    expect(useThemeStore.getState().theme).toBe('light')
    // 覆盖收在 applyTheme 唯一入口：布局重挂 / 用户切主题再调一次也不会把外壳冲掉
    applyTheme('light')
    expect(document.documentElement.classList.contains('studio')).toBe(true)

    unmount()
    expect(document.documentElement.classList.contains('light')).toBe(true)
    expect(document.documentElement.classList.contains('studio')).toBe(false)
    expect(effectiveTheme()).toBe('light')
  })

  it('问数模式不动主题：没有额外授权时页面主题零变化', () => {
    setup([QUERY], 'analyst')
    expect(document.documentElement.classList.contains('light')).toBe(true)
    expect(effectiveTheme()).toBe('light')
  })

  it('覆盖不落 persist：刷新后用户的主题不能被永久顶掉', () => {
    setup([QUERY, STUDIO], 'studio')
    expect(effectiveTheme()).toBe('studio')

    const raw = localStorage.getItem('chatbi-theme') || '{}'
    expect(raw).not.toMatch(/surfaceOverride/)

    setThemeOverride(null)
    expect(effectiveTheme()).toBe('light')
    expect(document.documentElement.classList.contains('light')).toBe(true)
  })

  it('图表链路读生效主题：主题包与明暗判定不得再读用户保存的主题', () => {
    for (const rel of ['../../components/DashboardChart.tsx', '../../hooks/useChartDesign.ts']) {
      const src = readFileSync(resolve(__dirname, rel), 'utf-8')
      expect(src).not.toMatch(/useThemeStore\(s => s\.theme\)/)
      expect(src).toMatch(/useEffectiveTheme\(\)/)
    }
  })

  it('Studio 外壳必须真的定义了表面令牌（否则页面会停在 :root 的 AS 暗色上）', () => {
    const css = readFileSync(resolve(__dirname, '../../styles/globals.css'), 'utf-8')
    const block = css.match(/\.studio\s*\{([\s\S]*?)\n\s*\}/)
    expect(block).toBeTruthy()
    // 中性灰（不是 :root 的蓝灰）+ 小圆角：IDEA 厚重感的两个硬指标
    expect(block![1]).toMatch(/--background:\s*220 6% 12%/)
    expect(block![1]).toMatch(/--radius:\s*0\.375rem/)
    expect(block![1]).toMatch(/--border:\s*225 6% 24%/)
  })

  it('文案走 page.modeQuery（modeQuest 已退役），模式配色不得写死裸 hex', () => {
    const src = readFileSync(resolve(__dirname, '../Chat.tsx'), 'utf-8')
    expect(src).not.toMatch(/modeQuest/)
    expect(src).toMatch(/t\('page\.modeQuery'\)/)
    const modeLines = src.split('\n').filter(l => l.includes('amber-') || l.includes('modeQuery'))
    expect(modeLines.join('\n')).not.toMatch(/#[0-9a-fA-F]{3,8}/)
  })

  it('切到 Studio：会话历史重拉为 Studio 作用域，不混问数会话', async () => {
    const listCalls = () => mockClient.get.mock.calls
      .filter(c => c[0] === '/chat/conversations')
      .map(c => (c[1] as any)?.params)
    mockClient.get.mockImplementation((url: string) => {
      if (url === '/chat/as-bots') return Promise.resolve({ data: [QUERY, STUDIO] })
      if (url === '/chat/conversations') {
        return Promise.resolve({ data: { items: [], total: 0, limit: 20, offset: 0, has_more: false } })
      }
      return Promise.resolve({ data: [] })
    })
    useChatStore.setState({
      selectedWorkspaceId: 7, asBots: [QUERY, STUDIO], selectedAsBotKey: 'analyst',
      asBotsLoaded: true, messages: [], currentConvId: null, loading: false, stopping: false,
      conversations: [], conversationError: null,
    } as any)
    render(<MemoryRouter><Chat /></MemoryRouter>)

    // 挂载时作用域未变：不许因为模式 effect 多打一次列表请求
    await waitFor(() => expect(screen.getByRole('tab', { name: /Studio/ })).toBeInTheDocument())
    expect(listCalls()).toHaveLength(0)

    fireEvent.click(screen.getByRole('tab', { name: /Studio/ }))

    await waitFor(() => expect(listCalls().length).toBe(1))
    expect(listCalls()[0]).toMatchObject({ workspace_id: 7, as_bot_key: 'studio' })
    expect(listCalls()[0]).not.toHaveProperty('exclude_extra_granted')
  })
})
