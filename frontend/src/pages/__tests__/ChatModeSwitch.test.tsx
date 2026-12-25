// Query / Studio 双模式的 **UI 区分** 契约（Studio 会话表面入口 + 会话徽章 + 整页强调色 + 输入提示）。
//
// 锁死四条：
// 1. **顶部不放助手切换器**（用户拍板 2026-12-24）：它与输入框里的 `/` 快捷方式歧义 ——
//    两处都能“选智能体”但语义不同（切换器换会话归属主助手且必新开会话，`/` 只
//    钉本轮要协调的子智能体）。真要用某个领域助手 → `/` 里选它。
//    Studio 仍是单独一个入口（它是另一种会话表面，不是“换个人”）：
//    有顶栏挂载槽就 portal 到公告旁，没槽位就页内原位渲染（不能因为换壳就没入口）。
// 2. Studio 不可达时页面外观零变化（单助手用户不该因为后端多登记了一个 bot 就冒出徽标）。
// 3. **表面切换会新开会话，必须提醒**：当前会话已有内容时点 Studio 先弹确认（取消不得切），
//    空会话则直接切 + toast 告知（没东西会丢，不制造无谓打断）。
// 4. 问数 Tab 文案固定走 page.modeQuery（= Query）；旧的 modeQuest 已退役，不得回潮。
// 5. 切换即换模式：徽标 / 输入框 placeholder / 欢迎语副标题 / 页面强调色同走一个判定（studioMode）。
// 6. 配色不写死裸 hex：问数走主题主色，Studio 走琥珀；Studio 入口自带过渡动画与 motion-reduce 守卫。
// 7. Studio 模式整页换 Studio 外壳（IDEA 式厚重感）：临时覆盖表面主题，
//    **不改用户保存的主题**，离开本页/切回 Query 即恢复；覆盖收在 themeStore.applyTheme 唯一入口。
// 8. 覆盖**不得落 persist**（否则刷新一次就把用户的主题永久顶掉）；
//    图表主题包 / 明暗判定必须读生效主题，不能停在用户保存的主题上（页面暗、图表浅的割裂）。
// 9. 切模式即换会话历史作用域：Studio 只列当前 Studio 表面 AS-BOT 的会话，问数列其余的；
//    作用域没变（挂载、离开再回来）不得多打一次列表请求。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { TooltipProvider } from '../../components/ui/tooltip'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import Chat from '../Chat'
import { CHAT_HEADER_SLOT_ID } from '../../components/chat/StudioSurfaceEntry'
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
  chat_surface: 'studio',
}

/** 顶部模式色带：只有 Studio 表面才铺（问数模式不渲染） */
const accentStrip = () => document.querySelector('.from-amber-500')
const modeBadge = (kind: 'query' | 'studio') => document.querySelector(`[data-chat-mode="${kind}"]`)
/** Studio 会话表面入口（已不在助手切换器里）：按业务名找按钮 */
const studioEntryBtn = () => screen.getByRole('button', { name: /Studio/ })
/** portal 用例手工插到 body 的顶栏槽位：afterEach 必须清掉，否则后续用例会被 portal 进去 */
let mountedSlot: HTMLElement | null = null

/** 应用入口把 TooltipProvider 挂在 main.tsx（与生产同构），测试自己补上这一层 */
const renderChat = () => render(
  <TooltipProvider>
    <MemoryRouter><Chat /></MemoryRouter>
  </TooltipProvider>,
)

const setup = (asBots: ChatAsBot[], selectedAsBotKey: string | null) => {
  useChatStore.setState({
    asBots, selectedAsBotKey, asBotsLoaded: true,
    messages: [], currentConvId: null, loading: false, stopping: false,
    // 工作空间留空：避免挂载后 loadAsBots 把注入的候选覆盖成空清单
    selectedWorkspaceId: 0, conversations: [],
  } as any)
  return renderChat()
}

describe('Query / Studio 模式切换的 UI 区分', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    // 主题定死为亮色：暗色覆盖的断言不能靠 persist/默认值碰运气
    useThemeStore.setState({ theme: 'light', isDark: false })
    setThemeOverride(null)
    applyTheme('light')
  })
  afterEach(() => { cleanup(); setThemeOverride(null); mountedSlot?.remove(); mountedSlot = null })

  it('Studio 不混在助手切换器里：只有一个问数助手时不出切换器，但顶栏式 Studio 入口与徽标在', () => {
    setup([QUERY, STUDIO], 'analyst')

    // 切换器只放同表面的领域助手：只有一个问数助手 = 没有可切换的东西
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument()
    // Studio 被摘成独立入口（不再是 role=tab）
    const entry = studioEntryBtn()
    expect(entry).toBeInTheDocument()
    expect(entry).toHaveAttribute('aria-pressed', 'false')
    expect(entry).toHaveAttribute('data-studio-active', '0')

    expect(modeBadge('query')).toBeTruthy()
    expect(accentStrip()).toBeNull()
    expect(screen.getByPlaceholderText('输入你的数据查询问题…')).toBeInTheDocument()
  })

  it('切到 Studio：徽标 / placeholder / 欢迎语 / 强调色一起换成 Studio 口径', () => {
    setup([QUERY, STUDIO], 'analyst')

    // 空会话：没有东西会丢，直接切 + toast 告知新会话已开始（不弹无谓确认）
    fireEvent.click(studioEntryBtn())

    expect(useChatStore.getState().selectedAsBotKey).toBe('studio')
    expect(modeBadge('studio')).toBeTruthy()
    expect(modeBadge('query')).toBeNull()
    expect(accentStrip()).toBeTruthy()
    expect(screen.getByPlaceholderText('输入你要交给「Studio 开发模式」的任务…')).toBeInTheDocument()
    expect(screen.getByText(/当前为「Studio 开发模式」模式/)).toBeInTheDocument()
  })

  it('顶部不再放助手切换器：多个问数助手也不出切换器（选智能体只走 `/`）', () => {
    const CHATBI: ChatAsBot = {
      id: 7, as_bot_key: 'chatbi', name: 'chatbi', display_name: 'ChatBI 问数',
      description: '问数', models: [], is_default: false, available: true,
      grant_source: 'extra', chat_surface: 'chat',
    }
    setup([QUERY, CHATBI, STUDIO], 'analyst')

    // 切换器与其动画残留都不得存在：它与输入框里的 `/` 快捷方式歧义（用户拍板 2026-12-24）
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument()
    expect(screen.queryByRole('tab')).toBeNull()
    expect(document.querySelector('[data-agent-pill="true"]')).toBeNull()
    // 会话仍归角色默认的问数助手：多登记一个 bot 不得把会话顶给别人
    expect(useChatStore.getState().selectedAsBotKey).toBe('analyst')
    // 但“这个会话归谁”仍要一眼可辨（Studio 可达时出徽标），且 Studio 入口在
    expect(modeBadge('query')).toBeTruthy()
    expect(studioEntryBtn()).toBeInTheDocument()
  })

  it('有顶栏挂载槽时，Studio 入口 portal 到槽位内（与公告并排），页内不留副本', async () => {
    const slot = document.createElement('div')
    slot.id = CHAT_HEADER_SLOT_ID
    document.body.appendChild(slot)
    mountedSlot = slot
    setup([QUERY, STUDIO], 'analyst')

    await waitFor(() => expect(slot.querySelector('[data-studio-entry="true"]')).toBeTruthy())
    // 双份入口 = 两个判定入口会飘，必须只有一份
    expect(document.querySelectorAll('[data-studio-entry="true"]')).toHaveLength(1)
  })

  it('Studio 入口自带过渡动画（切换器已撤，动画不能一起丢）', () => {
    setup([QUERY, STUDIO], 'analyst')

    const entry = studioEntryBtn()
    const cls = entry.getAttribute('class') || ''
    expect(cls).toMatch(/transition-all/)
    // 无障碍：系统要求减少动画时必须关掉过渡
    expect(cls).toMatch(/motion-reduce:transition-none/)
  })

  it('被额外授权的问数助手不穿 Studio 外壳（chat_surface 而非 grant_source 判表面）', () => {
    const CHATBI: ChatAsBot = {
      id: 7, as_bot_key: 'chatbi', name: 'chatbi', display_name: 'ChatBI 问数',
      description: '问数', models: [], is_default: false, available: true,
      grant_source: 'extra', chat_surface: 'chat',
    }
    // 会话直接绑到这个助手（历史会话恢复时的真实形态）；Studio 同时可达，
    // 用来验证“表面判定”真在起作用（而不是因为根本没 Studio 而假绿）
    setup([QUERY, CHATBI, STUDIO], 'chatbi')

    // 外壳判据没被顺带触发：徽标仍是问数、琥珀色带不铺、Studio 入口未激活、主题不被顶成 Studio
    expect(modeBadge('query')).toBeTruthy()
    expect(modeBadge('studio')).toBeNull()
    expect(accentStrip()).toBeNull()
    expect(studioEntryBtn()).toHaveAttribute('aria-pressed', 'false')
    expect(document.documentElement.classList.contains('studio')).toBe(false)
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
    renderChat()

    // 挂载时作用域未变：不许因为模式 effect 多打一次列表请求
    await waitFor(() => expect(studioEntryBtn()).toBeInTheDocument())
    expect(listCalls()).toHaveLength(0)

    fireEvent.click(studioEntryBtn())

    await waitFor(() => expect(listCalls().length).toBe(1))
    expect(listCalls()[0]).toMatchObject({ workspace_id: 7, as_bot_key: 'studio' })
    expect(listCalls()[0]).not.toHaveProperty('exclude_studio_surface')
  })
})
