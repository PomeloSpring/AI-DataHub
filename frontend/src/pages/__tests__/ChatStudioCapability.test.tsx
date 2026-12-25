// Studio 的「技能卡片（主区空态）+ 系统能力清单（最左侧菜单选中后）+ 产物面板默认打开」接线契约（页面级）。
//
// 锁六件事（用户 2026-12-12 口径）：
// 1. 空态给**技能卡片**（会话 AS-BOT 实际绑定的技能，来自 `/chat/slash-options`），点一张卡把它的
//    **预制对话模板**填进输入框（只填不发）；主区**不再铺「系统能力全景」** —— 最左侧菜单已经承担
//    同一个入口，主区再铺一遍等于同一入口画两处。问数模式两者都不渲染。
// 2. 清单列由**最左侧菜单**打开（写 `chatModeStore.capability`，页面只读）：请求带 capability +
//    服务端分页参数，条目显示业务名；「对话」把这一条挂成本轮目标，chip 显示「类型展示名：业务名」
//    而不是裸 kind key。清单列打开时技能卡片收起。
// 3. 「详情」**只在真有逐条深链时给**：看板/数据集有；本体与技能没有，面板头部写明原因，
//    不给一个跳过去找不到的链接；「知识库」列的是**内容管理条目**（知识库以内容管理为主体），
//    逐条动作是就地「编辑」而不是「详情」。
// 4. 清单加载失败显式报错 + 可重试（不静默成「没有条目」）。
// 5. Studio 的产物面板默认打开（空态也渲染），问数维持默认收起 —— 两套偏好分键存。
// 6. 「语义资产」这一项：本体 + 指标 + 维度三类同项，面板内按子类型切换（各按自己的码裁决，
//    不可用的一类如实禁用 + 写原因）；本体条目下挂可见对象（对象是本体的属性，不另开条目）；
//    指标/维度不可挂成本轮目标（`@` 不认这两类）→ 不给「对话」按钮。
import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup, act } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import Chat from '../Chat'
import { useChatStore, type ChatAsBot } from '../../stores/chatStore'
import { useChatModeStore } from '../../stores/chatModeStore'
import { studioDetailPath } from '../../components/chat/StudioCapabilityPanel'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() } }))

const SUB_KINDS = [
  { kind: 'ontology_model', label: '本体', available: true, reason: '' },
  { kind: 'metric', label: '指标', available: true, reason: '' },
  { kind: 'dimension', label: '维度', available: true, reason: '' },
]

// 服务端的全景分支**仍在**（后端只读 API 没删）：这里照样返回，用来证明主区不再渲染它 ——
// 一旦有人把全景搬回主区，这条用例立刻红。
const OVERVIEW = [
  {
    capability: 'data:ontology', label: '语义资产', kind: 'ontology_model', available: true, reason: '',
    total: 349, notes: [], error: '',
    sub: [
      { kind: 'ontology_model', label: '本体', available: true, reason: '', total: 1, error: '', notes: [] },
      { kind: 'metric', label: '指标', available: true, reason: '', total: 348, error: '', notes: [] },
      { kind: 'dimension', label: '维度', available: true, reason: '', total: 0, error: '', notes: [] },
    ],
  },
  { capability: 'system:dashboards', label: '看板', kind: 'dashboard', available: true, reason: '', total: 1, notes: [], error: '' },
  { capability: 'data:datasets', label: '数据集', kind: 'dataset', available: false, reason: '当前角色未授予「dataset:read」权限', total: 0, notes: [], error: '' },
  { capability: 'system:knowledge-base', label: '知识库', kind: 'content_article', available: true, reason: '', total: 2, notes: [], error: '' },
  { capability: 'system:skills', label: '技能', kind: 'skill', available: true, reason: '', total: 1, notes: [], error: '' },
]

const PANELS: Record<string, any> = {
  'system:dashboards': {
    capability: 'system:dashboards', label: '看板', kind: 'dashboard', keyword: '',
    items: [{ id: 12, name: '销售总览看板', extra: '按月汇总' }],
    total: 1, page: 1, page_size: 20, has_more: false, notes: [],
  },
  'data:ontology': {
    capability: 'data:ontology', label: '语义资产', kind: 'ontology_model', kind_label: '本体',
    pickable: true, sub_kinds: SUB_KINDS, keyword: '',
    items: [{
      id: 7, name: '交易本体',
      objects: [{ id: 'order', name: '订单' }, { id: 'customer', name: '客户' }],
    }],
    total: 1, page: 1, page_size: 20, has_more: false, notes: [],
  },
  'system:knowledge-base': {
    capability: 'system:knowledge-base', label: '知识库', kind: 'content_article',
    kind_label: '内容条目', keyword: '',
    items: [
      { id: 11, name: '口内扫描精度', extra: '技术白皮书｜已同步', slug: 'scan-accuracy',
        kb_sync: { kb_name: 'AI-Datahub内容知识库', state: 'synced', stale: false } },
      { id: 12, name: '没传上去的那篇', extra: '上次同步失败', slug: 'failed-one',
        kb_sync: { kb_name: 'AI-Datahub内容知识库', state: 'failed', stale: true, last_error: 'timeout' } },
    ],
    total: 2, page: 1, page_size: 20, has_more: false, notes: [],
  },
  'system:skills': {
    capability: 'system:skills', label: '技能', kind: 'skill', keyword: '',
    items: [{ id: 'data-analysis', name: '数据分析师', extra: '语义层取数剧本' }],
    total: 1, page: 1, page_size: 20, has_more: false, notes: [],
  },
}

/** 指标子类型：`@` 不认这个类型 → 服务端回 pickable=false，面板不得给「对话」按钮 */
const METRIC_PANEL = {
  capability: 'data:ontology', label: '语义资产', kind: 'metric', kind_label: '指标',
  pickable: false, sub_kinds: SUB_KINDS, keyword: '',
  items: [{ id: 3, name: '订单金额', extra: 'GMV' }],
  total: 1, page: 1, page_size: 20, has_more: false,
  notes: ['这里列的是已启用的口径行；停用或草稿状态的口径不在清单里，请到「本体平台 → 指标与维度」维护。'],
}

/** 维度子类型：本体那一类没码 → 如实禁用 + 写权限码原因（不静默少返） */
const DIMENSION_PANEL = {
  capability: 'data:ontology', label: '语义资产', kind: 'dimension', kind_label: '维度',
  pickable: false, keyword: '',
  sub_kinds: [
    { kind: 'ontology_model', label: '本体', available: false, reason: '当前角色未授予「ontology:read」权限' },
    { kind: 'metric', label: '指标', available: true, reason: '' },
    { kind: 'dimension', label: '维度', available: true, reason: '' },
  ],
  items: [{ id: 9, name: '渠道', extra: '投放渠道' }],
  total: 1, page: 1, page_size: 20, has_more: false, notes: [],
}

/** 技能卡片的预制对话模板（服务端 SKILL.md frontmatter 的 `starter` 透出到 `/slash-options`） */
const SKILL_STARTER = '帮我按语义层分析上个月的订单金额趋势'
/** 卡面的一句短描述（frontmatter 的 `intent`）；长 description 只进 hover */
const SKILL_INTENT = '查数分析（语义层）'

const SLASH_OPTIONS = {
  skills: [{
    name: 'data-analysis', display_name: '数据分析师', description: '语义层取数剧本',
    intent: SKILL_INTENT, starter: SKILL_STARTER,
  }],
  tasks: [], commands: [], modes: [], scenes: [], scenes_hidden: 0,
  capabilities: [], capabilities_hidden: 0, capabilities_error: '',
}

/** 清单接口失败开关：验证「失败显式暴露 + 可重试」用 */
let panelFail = false

vi.mock('../../api/client', () => ({
  default: {
    get: vi.fn(async (url: string, cfg?: any) => {
      // Chat 在工作空间变化时会重拉 AS-BOT 清单，并把选中**重置为角色默认**（防权限放大）。
      // 这组用例锁的是「已经在 Studio / 已经在问数」，所以让这次重拉挂起，别把 setup 里的选中冲掉。
      if (url.includes('/chat/as-bots')) return new Promise<never>(() => {});
      if (url.includes('/chat/slash-options')) return { data: SLASH_OPTIONS }
      if (url.includes('/chat/studio-panel')) {
        const p = cfg?.params || {}
        // 只让**清单**请求失败（这条用例验的是清单的失败态）
        if (panelFail && p.capability) {
          throw { response: { status: 403, data: { detail: '当前角色未授予「dashboard:read」权限' } } }
        }
        if (!p.capability) return { data: { capabilities: OVERVIEW } }
        if (p.capability === 'data:ontology' && p.kind === 'metric') return { data: METRIC_PANEL }
        if (p.capability === 'data:ontology' && p.kind === 'dimension') return { data: DIMENSION_PANEL }
        return { data: PANELS[p.capability] }
      }
      if (url.includes('/chat/studio-targets')) return { data: { kinds: [] } }
      if (url.includes('/chat/conversations')) {
        return { data: { items: [], total: 0, limit: 20, offset: 0, has_more: false } }
      }
      return { data: [] }
    }),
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

// 内容编辑器只记录挂载参数：面板的「编辑」必须**复用**内容中心那一套编辑器（不另造第二套），
// 这里验的就是「点了之后确实把那篇的 slug 交给了它」，不去真拉正文
const { editorCalls } = vi.hoisted(() => ({ editorCalls: [] as any[] }))
vi.mock('../content/ArticleEditor', () => ({
  default: (props: any) => { editorCalls.push(props); return null },
}))

const QUERY: ChatAsBot = {
  id: 1, as_bot_key: 'analyst', name: 'analyst', display_name: '数据分析师',
  description: '问数', models: [], is_default: true, available: true, grant_source: 'role',
}
const STUDIO: ChatAsBot = {
  id: 99, as_bot_key: 'studio', name: 'studio', display_name: 'Studio 开发模式',
  description: '系统能力', models: [], is_default: false, available: true, grant_source: 'extra',
  chat_surface: 'studio',
}

/**
 * `capability` = 最左侧菜单当前选中的系统能力（WorkspaceLayout 写 `chatModeStore`，页面只读）。
 * 这里必须把 `studioMode`/`asBotKey` 一并**预置**成页面会算出来的值：页面挂载 effect 发现作用域没变
 * 就早退，不会用 `setMode` 把 `capability` 清空（预置成别的值会被清掉，清单列就打不开了）。
 */
const setup = (selectedAsBotKey: string, capability = '') => {
  useChatStore.setState({
    asBots: [QUERY, STUDIO], selectedAsBotKey, asBotsLoaded: true,
    messages: [], currentConvId: null, loading: false, stopping: false,
    selectedWorkspaceId: 301, conversations: [], conversationError: null,
  } as any)
  const isStudio = selectedAsBotKey === 'studio'
  useChatModeStore.setState({
    studioMode: isStudio, asBotKey: isStudio ? selectedAsBotKey : '', capability,
  })
  return render(<MemoryRouter><Chat /></MemoryRouter>)
}

const panelCalls = () => mockClient.get.mock.calls.filter(c => c[0] === '/chat/studio-panel')

describe('Studio 技能卡片（主区空态）与系统能力清单', () => {
  beforeAll(() => { Element.prototype.scrollIntoView = vi.fn() })

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    panelFail = false
    editorCalls.length = 0
    // 模式 store 是跨组件共享的：每条用例从「问数、未选能力」起步，别让上一条的状态漏进来
    useChatModeStore.setState({ studioMode: false, asBotKey: '', capability: '' })
  })

  afterEach(() => { cleanup() })

  it('空态给技能卡片：不再铺系统能力全景（最左侧菜单已承担同一入口）', async () => {
    setup('studio')

    await waitFor(() => expect(screen.getByText('技能卡片')).toBeInTheDocument())
    // 技能卡片来自 `/slash-options` 的 skills（与 `/` 菜单同一份，不另发请求）
    expect(screen.getByRole('button', { name: /数据分析师/ })).toBeInTheDocument()
    // 卡面只放业务名 + 一句短描述；模板不铺在卡上（点一下才进输入框）
    expect(screen.getByText(SKILL_INTENT)).toBeInTheDocument()
    expect(screen.queryByText(SKILL_STARTER)).toBeNull()
    // 全景那一套即使服务端仍返回，主区也不渲染
    expect(screen.queryByText('系统能力全景')).toBeNull()
    expect(screen.queryByText('语义资产')).toBeNull()
    // 也不为全景打请求
    expect(panelCalls()).toHaveLength(0)
  })

  it('点一张技能卡 → 预制对话模板填进输入框（只填不发）', async () => {
    setup('studio')

    fireEvent.click(await screen.findByRole('button', { name: /数据分析师/ }))

    await waitFor(() => expect(screen.getByDisplayValue(SKILL_STARTER)).toBeInTheDocument())
    // 模板是给人改的：不得顺手替用户发出去（发消息的第一步是建会话）
    const created = mockClient.post.mock.calls.filter(c => String(c[0]).includes('/chat/conversations'))
    expect(created).toHaveLength(0)
  })

  it('问数模式不渲染技能卡片，产物面板仍默认收起', async () => {
    setup('analyst')
    await waitFor(() => expect(screen.getByPlaceholderText('输入你的数据查询问题…')).toBeInTheDocument())
    expect(screen.queryByText('技能卡片')).toBeNull()
    expect(screen.queryByText('系统能力全景')).toBeNull()
    expect(screen.queryByLabelText('会话侧栏')).toBeNull()
  })

  it('最左侧菜单选中某项能力 → 清单列打开：服务端分页参数、条目显示业务名、「对话」挂成 chip（不露裸 kind key）', async () => {
    setup('studio', 'system:dashboards')

    await waitFor(() => expect(screen.getByText('销售总览看板')).toBeInTheDocument())
    const listCall = panelCalls().find(c => (c[1] as any)?.params?.capability === 'system:dashboards')
    expect(listCall?.[1]).toMatchObject({
      params: { workspace_id: 301, capability: 'system:dashboards', q: '', as_bot_key: 'studio', page: 1, page_size: 20 },
    })
    // 清单列接管主区：技能卡片让位
    expect(screen.queryByText('技能卡片')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: '对话' }))
    // chip 显示「类型展示名：业务名」，不是裸 kind key（ui-resource-display）
    await waitFor(() => expect(document.body.textContent).toContain('看板：销售总览看板'))
    expect(document.body.textContent).not.toContain('dashboard：')
    // 已挂上的条目按钮变「已挂到对话」且不可重复点
    const picked = screen.getByRole('button', { name: '已挂到对话' })
    expect(picked).toBeDisabled()
  })

  it('「详情」只在真有逐条深链时给：看板有；本体没有并写明原因', async () => {
    setup('studio', 'system:dashboards')
    await waitFor(() => expect(screen.getByText('销售总览看板')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: '详情' })).toHaveAttribute('title', '/ws/301/dashboards/12')

    // 换一类没有逐条详情页的能力：不给死链，头部写明原因
    fireEvent.click(screen.getByRole('button', { name: '关闭清单' }))
    await waitFor(() => expect(screen.queryByText('销售总览看板')).toBeNull())
    act(() => { useChatModeStore.getState().setCapability('data:ontology') })

    await waitFor(() => expect(screen.getByText('交易本体')).toBeInTheDocument())
    expect(screen.queryByRole('button', { name: '详情' })).toBeNull()
    expect(screen.getByText(/暂无逐条详情页/)).toBeInTheDocument()
  })

  it('语义资产按子类型切换：指标/维度只供浏览，不给「对话」按钮', async () => {
    setup('studio', 'data:ontology')

    await waitFor(() => expect(screen.getByText('交易本体')).toBeInTheDocument())
    // 三类同项；默认落在本体（服务端落到第一个可用子类型）
    expect(screen.getByRole('tab', { name: '本体' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('tab', { name: '指标' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '维度' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: '指标' }))
    await waitFor(() => expect(screen.getByText('订单金额')).toBeInTheDocument())
    // 切换走的是服务端 `kind` 参数（不是前端另存一份清单）
    const metricCall = panelCalls().find(c => (c[1] as any)?.params?.kind === 'metric')
    expect(metricCall?.[1]).toMatchObject({ params: { capability: 'data:ontology', kind: 'metric' } })
    expect(screen.getByRole('tab', { name: '指标' })).toHaveAttribute('aria-selected', 'true')
    // 指标不在 `@` 的类型里：不给一个挂了也发不出去的目标，并在头部写明
    expect(screen.queryByRole('button', { name: '对话' })).toBeNull()
    expect(screen.getByText(/只供浏览/)).toBeInTheDocument()
  })

  it('不可用的子类型如实禁用并写权限码原因（不静默少返）', async () => {
    setup('studio', 'data:ontology')
    await waitFor(() => expect(screen.getByText('交易本体')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('tab', { name: '维度' }))
    await waitFor(() => expect(screen.getByText('渠道')).toBeInTheDocument())
    const ontologyTab = screen.getByRole('tab', { name: '本体' })
    expect(ontologyTab).toBeDisabled()
    expect(ontologyTab.getAttribute('title')).toContain('ontology:read')
  })

  it('本体列的是本体清单：条目是本体，对象作为属性可展开看全量，「对话」挂的是本体', async () => {
    setup('studio', 'data:ontology')

    await waitFor(() => expect(screen.getByText('交易本体')).toBeInTheDocument())
    // 对象不另开条目：清单里只有本体自己，对象折叠着
    expect(screen.queryByText('订单')).toBeNull()
    expect(screen.getByText('含 2 个对象')).toBeInTheDocument()

    fireEvent.click(screen.getByText('含 2 个对象'))
    expect(screen.getByText('订单')).toBeInTheDocument()
    expect(screen.getByText('客户')).toBeInTheDocument()

    // 「对话」挂的是本体本身（chip 显示类型展示名 + 本体业务名，不露裸 kind key）
    fireEvent.click(screen.getByRole('button', { name: '对话' }))
    await waitFor(() => expect(document.body.textContent).toContain('本体：交易本体'))
    expect(document.body.textContent).not.toContain('ontology_model：')
  })

  it('「知识库」列的是内容管理条目：给就地「编辑」不给「详情」死链，同步失败原因如实显示', async () => {
    setup('studio', 'system:knowledge-base')

    await waitFor(() => expect(screen.getByText('口内扫描精度')).toBeInTheDocument())
    expect(screen.getByText('技术白皮书｜已同步')).toBeInTheDocument()
    // 失败的那篇照样列出并写明原因（静默丢掉会让人以为条目没了）
    expect(screen.getByText('上次同步失败：timeout')).toBeInTheDocument()
    // 内容条目没有逐条详情页：给「编辑」不给死链
    expect(screen.queryByRole('button', { name: '详情' })).toBeNull()
    expect(screen.getAllByRole('button', { name: '编辑' })).toHaveLength(2)

    // 「编辑」把这一篇交给内容编辑器（复用内容中心那一套，不另造第二套）
    fireEvent.click(screen.getAllByRole('button', { name: '编辑' })[0])
    await waitFor(() => expect(
      editorCalls.some(c => c.open === true && c.slug === 'scan-accuracy')).toBe(true))

    // 「对话」挂 chip 用的是**条目类型**展示名（服务端 kind_label），不露裸 kind key
    fireEvent.click(screen.getAllByRole('button', { name: '对话' })[0])
    await waitFor(() => expect(document.body.textContent).toContain('内容条目：口内扫描精度'))
    expect(document.body.textContent).not.toContain('content_article：')
  })

  it('清单加载失败：显式报服务端原因并可重试，不静默成「没有条目」', async () => {
    panelFail = true
    setup('studio', 'system:dashboards')

    await waitFor(() => expect(screen.getByRole('alert')).toBeInTheDocument())
    expect(screen.getByRole('alert').textContent).toContain('当前角色未授予「dashboard:read」权限')
    // 不得静默成「这个能力下没有条目」：清单自己的空态文案（失败时 label 回退成中性标题）不能出现
    expect(screen.queryByText('还没有系统能力清单')).toBeNull()

    panelFail = false
    fireEvent.click(screen.getByRole('button', { name: '重试' }))
    await waitFor(() => expect(screen.getByText('销售总览看板')).toBeInTheDocument())
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('Studio 产物面板默认打开（空态也渲染），且与问数偏好分键存', async () => {
    setup('studio')
    await waitFor(() => expect(screen.getByLabelText('会话侧栏')).toBeInTheDocument())
    // 收起后记在 Studio 自己的键上，不覆盖问数那条
    fireEvent.click(screen.getByRole('button', { name: '收起会话侧栏' }))
    await waitFor(() => expect(screen.queryByLabelText('会话侧栏')).toBeNull())
    expect(localStorage.getItem('chat.sidePanel.open.studio')).toBe('0')
    expect(localStorage.getItem('chat.sidePanel.open')).toBeNull()
  })
})

describe('逐条详情深链（不给死链）', () => {
  it('看板要有工作空间才有深链；数据集有；内容条目/本体/技能都没有', () => {
    expect(studioDetailPath('dashboard', { id: 12, name: 'A' }, 301)).toBe('/ws/301/dashboards/12')
    expect(studioDetailPath('dashboard', { id: 12, name: 'A' }, 0)).toBeNull()
    expect(studioDetailPath('dataset', { id: 7, name: 'D' }, 301)).toBe('/data/datasets/7')
    // 内容条目的逐条动作是就地「编辑」：另造详情深链等于把同一篇内容拆成两个入口
    expect(studioDetailPath('content_article', { id: 11, name: '口内扫描精度', slug: 'scan-accuracy' }, 301))
      .toBeNull()
    expect(studioDetailPath('ontology_model', { id: 7, name: '交易本体' }, 301)).toBeNull()
    expect(studioDetailPath('ontology_object', { id: 'order', name: '订单' }, 301)).toBeNull()
    expect(studioDetailPath('skill', { id: 'data-analysis', name: '数据分析师' }, 301)).toBeNull()
  })
})
