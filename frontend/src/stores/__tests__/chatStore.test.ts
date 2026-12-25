import { describe, it, expect, beforeEach, vi } from 'vitest'
import { useChatStore, deriveTitle, saveMessages, hasModelStats, CONV_PAGE_SIZE, type ChatMessage } from '../chatStore'
import { ensureUploadName, filesFromClipboard, validateLocalAttachment } from '../chatStore'
import { useAsBotStore } from '../asBotStore'
import { useChatModeStore } from '../chatModeStore'
// spy 句柄取自被 mock 的 'sonner'：业务代码走 @/lib/toast 包装器，它会调到这里的 spy
import { toast } from 'sonner'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() } }))

// Mock the axios client
vi.mock('../../api/client', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
  },
}))

import client from '../../api/client'
const mockClient = vi.mocked(client)

describe('deriveTitle', () => {
  it('returns first 30 chars of first user message', () => {
    const messages: ChatMessage[] = [
      { role: 'user', content: '这是一段很长的用户消息内容超过三十个字符应该被截断显示' },
      { role: 'assistant', content: '回复' },
    ]
    const title = deriveTitle(messages)
    expect(title).toBeDefined()
    expect(title!.length).toBeLessThanOrEqual(33) // 30 + '...'
    expect(title).toContain('这是一段很长的用户消息内容')
  })

  it('returns undefined when no user messages', () => {
    const messages: ChatMessage[] = [
      { role: 'assistant', content: 'Hello' },
    ]
    expect(deriveTitle(messages)).toBeUndefined()
  })

  it('returns undefined for empty messages', () => {
    expect(deriveTitle([])).toBeUndefined()
  })

  it('does not truncate short messages', () => {
    const messages: ChatMessage[] = [
      { role: 'user', content: '短消息' },
    ]
    const title = deriveTitle(messages)
    expect(title).toBe('短消息')
  })

  it('truncates at 30 characters with ellipsis', () => {
    const longContent = 'A'.repeat(50)
    const messages: ChatMessage[] = [
      { role: 'user', content: longContent },
    ]
    const title = deriveTitle(messages)
    expect(title).toBe('A'.repeat(30) + '...')
  })
})

describe('chatStore', () => {
  beforeEach(() => {
    useChatStore.setState({
      conversations: [],
      conversationError: null,
      convTotal: 0,
      convHasMore: false,
      convNextOffset: 0,
      loadingMoreConversations: false,
      selectedWorkspaceId: 0,
      currentConvId: null,
      messages: [],
      loading: false,
      loadingStep: '',
      abortController: null,
      selectedDsId: 0,
      datasources: [],
      selectedModelId: null,
      llmModels: [],
      selectedAsBotKey: null,
      asBots: [],
    })
    // 模式 store 是模块级单例：前一条用例切到 Studio 后不清零，后面问数用例的
    // 请求参数会被污染成 Studio 作用域。
    useChatModeStore.setState({ studioMode: false, asBotKey: '', capability: '' })
    vi.clearAllMocks()
    window.localStorage.clear()
  })

  describe('loadConversations', () => {
    it('loads conversations from API', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      const convs = [
        { id: 1, title: 'Conv 1', datasource_id: 1, created_at: '2024-01-01', updated_at: '2024-01-01' },
        { id: 2, title: 'Conv 2', datasource_id: 1, created_at: '2024-01-02', updated_at: '2024-01-02' },
      ]
      mockClient.get.mockResolvedValue({ data: { items: convs, total: 2, limit: 20, offset: 0, has_more: false } })

      await useChatStore.getState().loadConversations()
      expect(useChatStore.getState().conversations).toEqual(convs)
      // 首屏只取一页（默认 20 条），不是一次拉全量；问数侧排除额外授权（Studio）的会话
      expect(mockClient.get).toHaveBeenCalledWith('/chat/conversations', {
        params: { workspace_id: 7, exclude_studio_surface: true, limit: CONV_PAGE_SIZE, offset: 0 },
      })
    })

    it('首屏记下服务端总数与是否还有下一页', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      const items = Array.from({ length: CONV_PAGE_SIZE }, (_, i) => ({ id: i + 1, title: `C${i + 1}` }))
      mockClient.get.mockResolvedValue({ data: { items, total: 128, limit: CONV_PAGE_SIZE, offset: 0, has_more: true } })

      await useChatStore.getState().loadConversations()
      const s = useChatStore.getState()
      expect(s.conversations).toHaveLength(CONV_PAGE_SIZE)
      expect(s.convTotal).toBe(128)
      expect(s.convHasMore).toBe(true)
      expect(s.convNextOffset).toBe(CONV_PAGE_SIZE)
    })

    it('handles API error gracefully', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      mockClient.get.mockRejectedValue(new Error('Network error'))

      await useChatStore.getState().loadConversations()
      expect(useChatStore.getState().conversations).toEqual([])
      expect(useChatStore.getState().conversationError).toBe('会话列表加载失败，请重试')
    })

    it('响应既不是数组也没有 items 时报错，不当成“没有会话”', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      mockClient.get.mockResolvedValue({ data: { total: 0 } })

      await useChatStore.getState().loadConversations()
      expect(useChatStore.getState().conversations).toEqual([])
      expect(useChatStore.getState().conversationError).toBe('会话列表加载失败，请重试')
    })

    it('未选择工作空间时不请求全量会话', async () => {
      await useChatStore.getState().loadConversations()
      expect(mockClient.get).not.toHaveBeenCalled()
    })

    it('Studio 模式只列当前额外授权 AS-BOT 的会话（与问数历史分开）', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      useChatModeStore.setState({ studioMode: true, asBotKey: 'studio' })
      mockClient.get.mockResolvedValue({ data: { items: [], total: 0, limit: 20, offset: 0, has_more: false } })

      await useChatStore.getState().loadConversations()
      expect(mockClient.get).toHaveBeenCalledWith('/chat/conversations', {
        params: { workspace_id: 7, as_bot_key: 'studio', limit: CONV_PAGE_SIZE, offset: 0 },
      })
    })

    it('额外授权模式但 key 为空时不拿空 key 精确过滤（会列全部，等于没分）', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      useChatModeStore.setState({ studioMode: true, asBotKey: '' })
      mockClient.get.mockResolvedValue({ data: { items: [], total: 0, limit: 20, offset: 0, has_more: false } })

      await useChatStore.getState().loadConversations()
      expect(mockClient.get).toHaveBeenCalledWith('/chat/conversations', {
        params: { workspace_id: 7, exclude_studio_surface: true, limit: CONV_PAGE_SIZE, offset: 0 },
      })
    })

    it('切换工作空间后忽略旧列表响应并清理旧消息', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      useChatStore.setState({ messages: [{ role: 'user', content: '旧消息' }] })
      let finish!: (value: any) => void
      mockClient.get.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      const old = useChatStore.getState().loadConversations()
      useChatStore.getState().setSelectedWorkspaceId(8)
      mockClient.get.mockResolvedValueOnce({ data: [{ id: 8, title: '新空间会话' }] })
      await useChatStore.getState().loadConversations()
      finish({ data: [{ id: 7, title: '旧空间会话' }] })
      await old
      expect(useChatStore.getState().conversations).toEqual([{ id: 8, title: '新空间会话' }])
      expect(useChatStore.getState().messages).toEqual([])
    })
  })

  describe('loadMoreConversations', () => {
    const page = (ids: number[], offset: number, total: number) => ({
      data: {
        items: ids.map(id => ({ id, title: `C${id}` })),
        total, limit: CONV_PAGE_SIZE, offset, has_more: offset + ids.length < total,
      },
    })

    it('把下一页接到列表尾部，游标按服务端返回推进', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      mockClient.get.mockResolvedValueOnce(page([1, 2], 0, 4))
      await useChatStore.getState().loadConversations()
      mockClient.get.mockResolvedValueOnce(page([3, 4], 2, 4))

      await useChatStore.getState().loadMoreConversations()
      const s = useChatStore.getState()
      expect(s.conversations.map(c => c.id)).toEqual([1, 2, 3, 4])
      expect(s.convNextOffset).toBe(4)
      expect(s.convHasMore).toBe(false)
      expect(mockClient.get).toHaveBeenLastCalledWith('/chat/conversations', {
        params: { workspace_id: 7, exclude_studio_surface: true, limit: CONV_PAGE_SIZE, offset: 2 },
      })
    })

    it('续载与首屏同作用域：Studio 模式翻页不会把问数会话接进来', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      useChatModeStore.setState({ studioMode: true, asBotKey: 'studio' })
      mockClient.get.mockResolvedValueOnce(page([1, 2], 0, 4))
      await useChatStore.getState().loadConversations()
      mockClient.get.mockResolvedValueOnce(page([3, 4], 2, 4))

      await useChatStore.getState().loadMoreConversations()
      expect(mockClient.get).toHaveBeenLastCalledWith('/chat/conversations', {
        params: { workspace_id: 7, as_bot_key: 'studio', limit: CONV_PAGE_SIZE, offset: 2 },
      })
    })

    it('按 id 去重：翻页期间新会话插到最前不会重行', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      mockClient.get.mockResolvedValueOnce(page([1, 2], 0, 4))
      await useChatStore.getState().loadConversations()
      // 本地新建了一条（服务端集合整体后移一位），下一页首条与已加载尾条重叠
      useChatStore.setState(s => ({
        conversations: [{ id: 99, title: '新', datasource_id: 0, created_at: '', updated_at: '' }, ...s.conversations],
      }))
      mockClient.get.mockResolvedValueOnce(page([2, 3], 2, 5))

      await useChatStore.getState().loadMoreConversations()
      expect(useChatStore.getState().conversations.map(c => c.id)).toEqual([99, 1, 2, 3])
    })

    it('没有下一页时不发请求', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      mockClient.get.mockResolvedValueOnce(page([1, 2], 0, 2))
      await useChatStore.getState().loadConversations()
      mockClient.get.mockClear()

      await useChatStore.getState().loadMoreConversations()
      expect(mockClient.get).not.toHaveBeenCalled()
    })

    it('加载中不重复发请求（滚到底多次只发一次）', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      mockClient.get.mockResolvedValueOnce(page([1, 2], 0, 4))
      await useChatStore.getState().loadConversations()
      let finish!: (value: any) => void
      mockClient.get.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))

      const first = useChatStore.getState().loadMoreConversations()
      await useChatStore.getState().loadMoreConversations()
      expect(mockClient.get).toHaveBeenCalledTimes(2)  // 首屏 1 + 续载 1
      finish(page([3, 4], 2, 4))
      await first
      expect(useChatStore.getState().loadingMoreConversations).toBe(false)
    })

    it('续载失败显式报错，且不留“加载中”死状态', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      mockClient.get.mockResolvedValueOnce(page([1, 2], 0, 4))
      await useChatStore.getState().loadConversations()
      mockClient.get.mockRejectedValueOnce(new Error('Network error'))

      await useChatStore.getState().loadMoreConversations()
      const s = useChatStore.getState()
      expect(s.loadingMoreConversations).toBe(false)
      expect(s.conversationError).toBe('更多会话加载失败，请重试')
      // 已加载的那页不许被清掉
      expect(s.conversations.map(c => c.id)).toEqual([1, 2])
      expect(s.convHasMore).toBe(true)
    })

    it('重拉首屏会作废在途的续载（两路响应不互相覆盖）', async () => {
      useChatStore.getState().setSelectedWorkspaceId(7)
      mockClient.get.mockResolvedValueOnce(page([1, 2], 0, 6))
      await useChatStore.getState().loadConversations()
      let finish!: (value: any) => void
      mockClient.get.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      const stale = useChatStore.getState().loadMoreConversations()
      mockClient.get.mockResolvedValueOnce(page([1, 2, 3], 0, 3))
      await useChatStore.getState().loadConversations()
      finish(page([3, 4], 2, 6))
      await stale

      const s = useChatStore.getState()
      expect(s.conversations.map(c => c.id)).toEqual([1, 2, 3])
      expect(s.convHasMore).toBe(false)
      expect(s.loadingMoreConversations).toBe(false)
    })
  })

  describe('loadDatasources', () => {
    it('loads datasources and auto-selects default', async () => {
      const datasources = [
        { id: 1, name: 'DS1', db_type: 'doris' },
        { id: 2, name: 'DS2', db_type: 'mysql', is_default: true },
      ]
      mockClient.get.mockResolvedValue({ data: datasources })

      await useChatStore.getState().loadDatasources()
      expect(useChatStore.getState().datasources).toEqual(datasources)
      expect(useChatStore.getState().selectedDsId).toBe(2)
    })

    it('auto-selects first datasource when no default', async () => {
      const datasources = [
        { id: 10, name: 'DS1', db_type: 'doris' },
      ]
      mockClient.get.mockResolvedValue({ data: datasources })
      useChatStore.setState({ selectedDsId: 0 })

      await useChatStore.getState().loadDatasources()
      expect(useChatStore.getState().selectedDsId).toBe(10)
    })

    it('preserves existing selection', async () => {
      const datasources = [
        { id: 1, name: 'DS1', db_type: 'doris' },
        { id: 2, name: 'DS2', db_type: 'mysql' },
      ]
      mockClient.get.mockResolvedValue({ data: datasources })
      useChatStore.setState({ selectedDsId: 1 })

      await useChatStore.getState().loadDatasources()
      expect(useChatStore.getState().selectedDsId).toBe(1)
    })
  })

  describe('loadLLMModels', () => {
    it('loads models and auto-selects default', async () => {
      const models = [
        { id: 1, name: 'GPT-4', provider: 'openai', model_name: 'gpt-4', is_default: 0 },
        { id: 2, name: 'DeepSeek-V3', provider: 'deepseek', model_name: 'deepseek-chat', is_default: 1 },
      ]
      mockClient.get.mockResolvedValue({ data: models })

      await useChatStore.getState().loadLLMModels()
      expect(useChatStore.getState().llmModels).toEqual(models)
      expect(useChatStore.getState().selectedModelId).toBe(2)
    })
  })

  describe('setSelectedDsId', () => {
    it('updates selected datasource', () => {
      useChatStore.getState().setSelectedDsId(42)
      expect(useChatStore.getState().selectedDsId).toBe(42)
    })
  })

  describe('setSelectedModelId', () => {
    it('updates selected model', () => {
      useChatStore.getState().setSelectedModelId(5)
      expect(useChatStore.getState().selectedModelId).toBe(5)
    })

    it('allows null for default model', () => {
      useChatStore.setState({ selectedModelId: 5 })
      useChatStore.getState().setSelectedModelId(null)
      expect(useChatStore.getState().selectedModelId).toBeNull()
    })
  })

  describe('createConversation', () => {
    it('creates conversation and sets as current', async () => {
      mockClient.post.mockResolvedValue({
        data: { id: 100, title: '新对话', datasource_id: 1, created_at: '2024-01-01' },
      })
      useChatStore.setState({ selectedDsId: 1 })

      const id = await useChatStore.getState().createConversation()
      expect(id).toBe(100)
      expect(useChatStore.getState().currentConvId).toBe(100)
      expect(useChatStore.getState().messages).toEqual([])
      expect(useChatStore.getState().conversations[0].id).toBe(100)
    })

    it('把首条提问作为初始标题一起落库（列表不必等整轮结束才摆脱“新对话”）', async () => {
      mockClient.post.mockResolvedValue({
        data: { id: 101, title: '本月 GMV 趋势', datasource_id: 0, created_at: '2024-01-01' },
      })
      useChatStore.setState({ selectedDsId: 0 })

      await useChatStore.getState().createConversation('本月 GMV 趋势')
      expect(mockClient.post).toHaveBeenCalledWith('/chat/conversations',
        expect.objectContaining({ title: '本月 GMV 趋势' }))
      // 本地列表用服务端回包标题（与入库同一值），不自己拼一份
      expect(useChatStore.getState().conversations[0].title).toBe('本月 GMV 趋势')
    })

    it('上送当前选中的 AS-BOT：会话归属必须与发送时是同一个 key', async () => {
      mockClient.post.mockResolvedValue({
        data: { id: 102, title: '新对话', datasource_id: 0, created_at: '2024-01-01' },
      })
      useChatStore.setState({ selectedDsId: 0, selectedAsBotKey: 'studio' })

      await useChatStore.getState().createConversation()
      // 漏传会让会话行落成角色默认（问数）bot，随后 send 上送 Studio key 直接 409
      // 「切换 AS-BOT 需要新建会话」—— Studio 首条消息必炸。
      expect(mockClient.post).toHaveBeenCalledWith('/chat/conversations',
        expect.objectContaining({ as_bot_key: 'studio' }))
    })

    it('未选中 AS-BOT 时上送空串：服务端按角色默认解析，问数行为不变', async () => {
      mockClient.post.mockResolvedValue({
        data: { id: 103, title: '新对话', datasource_id: 0, created_at: '2024-01-01' },
      })
      useChatStore.setState({ selectedDsId: 0, selectedAsBotKey: null })

      await useChatStore.getState().createConversation()
      expect(mockClient.post).toHaveBeenCalledWith('/chat/conversations',
        expect.objectContaining({ as_bot_key: '' }))
    })
  })

  describe('首轮建会话的标题', () => {
    it('sendMessage 首轮用提问截断作为初始标题落库', async () => {
      const clipped = 'A'.repeat(30) + '...'
      mockClient.post.mockResolvedValue({
        data: { id: 88, title: clipped, datasource_id: 0, created_at: 'x' },
      })
      mockClient.put.mockResolvedValue({})
      const enc = new TextEncoder()
      const chunk = enc.encode('event: done\ndata: {"intent":"agent","reply":"ok","handled_by":"agent"}\n\n')
      let read = 0
      vi.stubGlobal('fetch', vi.fn(async () => ({
        ok: true,
        body: {
          getReader: () => ({
            read: async () => (read++ === 0 ? { done: false, value: chunk } : { done: true, value: undefined }),
            cancel: async () => {},
          }),
        },
      })))
      try {
        await useChatStore.getState().sendMessage('A'.repeat(40))
        expect(mockClient.post).toHaveBeenCalledWith('/chat/conversations',
          expect.objectContaining({ title: clipped }))
      } finally { vi.unstubAllGlobals() }
    })
  })

  describe('`/` 点名智能体被服务端拒', () => {
    /**
     * 计划 §六：`/` 指定 = pinned 语义，不在生效集内 → 403 显式拒，不静默忽略。
     * 不静默的前提是“拒因真能递到用户眼前”：只弹一个“发送失败（403）”等于把
     * 配置缺口伪装成模型行为（no-silent-degradation §1）。
     */
    const AGENT_403_DETAIL = '「ghost-bot」不在当前助手可协调的智能体清单里'
      + '（未授权、已停用或未配置）。可协调：运维分析助手'

    it('403 的 detail 必须进错误文案（含可协调清单），而不是只剩状态码', async () => {
      mockClient.put.mockResolvedValue({})
      const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => ({
        ok: false,
        status: 403,
        json: async () => ({ detail: AGENT_403_DETAIL }),
      }))
      vi.stubGlobal('fetch', fetchMock)
      useChatStore.setState({
        currentConvId: 88, pipelineMode: null, loading: false, stopping: false,
        draftRestore: null, selectedSiteCode: '', selectedDsId: 0,
        messages: [{ role: 'user', content: '帮我核对慢查询' }],
      })
      try {
        await useChatStore.getState().sendMessage('帮我核对慢查询', undefined, undefined,
          { agents: ['ghost-bot'] })
        // 上送的仍是 key（名字给模型看），而不是展示名
        expect(JSON.parse((fetchMock.mock.calls[0][1] as any).body).selected_agents)
          .toEqual(['ghost-bot'])
        const last = useChatStore.getState().messages[useChatStore.getState().messages.length - 1]
        expect(last.role).toBe('assistant')
        expect(last.error || '').toContain(AGENT_403_DETAIL)
        expect(last.error || '').toContain('403')
      } finally { vi.unstubAllGlobals() }
    })

    it('非 JSON 错误体（网关页）也不得静默：给得出状态码的可见文案', async () => {
      mockClient.put.mockResolvedValue({})
      vi.stubGlobal('fetch', vi.fn(async (_url: string, _init?: RequestInit) => ({
        ok: false, status: 403, json: async () => { throw new Error('not json') },
      })))
      useChatStore.setState({
        currentConvId: 88, pipelineMode: null, loading: false, stopping: false,
        draftRestore: null, selectedSiteCode: '', selectedDsId: 0,
        messages: [{ role: 'user', content: '帮我核对慢查询' }],
      })
      try {
        await useChatStore.getState().sendMessage('帮我核对慢查询', undefined, undefined,
          { agents: ['ghost-bot'] })
        const last = useChatStore.getState().messages[useChatStore.getState().messages.length - 1]
        expect(last.role).toBe('assistant')
        expect(last.error || '').toContain('403')
      } finally { vi.unstubAllGlobals() }
    })
  })

  describe('retryLastTurn', () => {
    it('重试本轮必须原样带上 Studio `@` 目标（否则模型不知道这轮指的是哪个对象）', async () => {
      mockClient.put.mockResolvedValue({})
      const enc = new TextEncoder()
      const chunk = enc.encode('event: done\ndata: {"intent":"agent","reply":"ok","handled_by":"agent"}\n\n')
      let read = 0
      // 形参必须声明：否则 vi.fn 推断出的 calls 元素是空元组，取 [1] 会在 tsc 下报 TS2493
      const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => ({
        ok: true,
        body: {
          getReader: () => ({
            read: async () => (read++ === 0 ? { done: false, value: chunk } : { done: true, value: undefined }),
            cancel: async () => {},
          }),
        },
      }))
      vi.stubGlobal('fetch', fetchMock)
      useChatStore.setState({
        currentConvId: 88,
        loading: false,
        stopping: false,
        draftRestore: null,
        messages: [
          {
            role: 'user',
            content: '把这个看板改成按月汇总',
            studioTargets: [{ kind: 'dashboard', id: 7, name: '销售看板' }],
          },
          { role: 'assistant', content: '', errorKind: 'failed', retryable: true },
        ],
      })
      try {
        await useChatStore.getState().retryLastTurn()
        const body = JSON.parse((fetchMock.mock.calls[0][1] as any).body)
        // 目标与 skills/scenes/command 同口径：不带就是“同样的话走了另一套上下文”
        expect(body.studio_targets).toEqual([{ kind: 'dashboard', id: 7, name: '销售看板' }])
      } finally { vi.unstubAllGlobals() }
    })
  })

  describe('switchConversation', () => {
    it('loads conversation messages', async () => {
      const messages: ChatMessage[] = [
        { role: 'user', content: 'Hello' },
        { role: 'assistant', content: 'Hi there' },
      ]
      mockClient.get.mockResolvedValue({
        data: { messages, datasource_id: 1 },
      })

      await useChatStore.getState().switchConversation(1)
      expect(useChatStore.getState().currentConvId).toBe(1)
      expect(useChatStore.getState().messages).toEqual(messages)
      expect(useChatStore.getState().selectedDsId).toBe(1)
    })

    it('handles API error gracefully', async () => {
      mockClient.get.mockRejectedValue(new Error('Not found'))

      await useChatStore.getState().switchConversation(999)
      expect(useChatStore.getState().currentConvId).toBeNull()
      expect(useChatStore.getState().messages).toEqual([])
    })
  })

  describe('deleteConversation', () => {
    it('清理失败时保留会话和消息，并显示可重试提示', async () => {
      const detail = '会话工作区清理未完成，记录仍保留；请重试删除'
      mockClient.delete.mockRejectedValueOnce({ response: { data: { detail } } })
      useChatStore.setState({
        conversations: [{ id: 1, title: 'A', datasource_id: 1, created_at: '', updated_at: '' }],
        currentConvId: 1, messages: [{ role: 'user', content: '保留' }],
      })
      await useChatStore.getState().deleteConversation(1)
      expect(useChatStore.getState().currentConvId).toBe(1)
      expect(useChatStore.getState().conversations).toHaveLength(1)
      expect(useChatStore.getState().messages[0].content).toBe('保留')
      expect(toast.error).toHaveBeenCalledWith(detail, expect.anything())
    })

    it('运行中会话删除被拒绝时提示先停止', async () => {
      const detail = '会话仍在执行或尚未确认停止，请停止后再删除'
      mockClient.delete.mockRejectedValueOnce({ response: { status: 409, data: { detail } } })
      useChatStore.setState({ currentConvId: 1, loading: true })
      await useChatStore.getState().deleteConversation(1)
      expect(useChatStore.getState().currentConvId).toBe(1)
      expect(useChatStore.getState().loading).toBe(true)
      expect(toast.error).toHaveBeenCalledWith(detail, expect.anything())
    })

    it('系统助手也显示清理失败原因，不提前移除历史', async () => {
      const detail = '当前实例无法访问该会话的存储节点，请在对应节点重试删除'
      mockClient.delete.mockRejectedValueOnce({ response: { data: { detail } } })
      useAsBotStore.setState({
        conversationId: 1, messages: [{ role: 'user', content: '保留' }],
        conversations: [{ id: 1, title: 'A', workspace_id: 0, datasource_id: 0, created_at: '', updated_at: '' }],
      })
      await useAsBotStore.getState().deleteConversation(1)
      expect(useAsBotStore.getState().conversationId).toBe(1)
      expect(useAsBotStore.getState().conversations).toHaveLength(1)
      expect(toast.error).toHaveBeenCalledWith(detail, expect.anything())
    })

    it('removes conversation from list', async () => {
      mockClient.delete.mockResolvedValue({})
      useChatStore.setState({
        conversations: [
          { id: 1, title: 'A', datasource_id: 1, created_at: '', updated_at: '' },
          { id: 2, title: 'B', datasource_id: 1, created_at: '', updated_at: '' },
        ],
        currentConvId: 1,
      })

      await useChatStore.getState().deleteConversation(1)
      expect(useChatStore.getState().conversations).toHaveLength(1)
      expect(useChatStore.getState().conversations[0].id).toBe(2)
      expect(useChatStore.getState().currentConvId).toBeNull()
      expect(useChatStore.getState().messages).toEqual([])
    })

    it('preserves current when deleting non-current', async () => {
      mockClient.delete.mockResolvedValue({})
      useChatStore.setState({
        conversations: [
          { id: 1, title: 'A', datasource_id: 1, created_at: '', updated_at: '' },
          { id: 2, title: 'B', datasource_id: 1, created_at: '', updated_at: '' },
        ],
        currentConvId: 2,
        messages: [{ role: 'user', content: 'keep' }],
      })

      await useChatStore.getState().deleteConversation(1)
      expect(useChatStore.getState().currentConvId).toBe(2)
      expect(useChatStore.getState().messages).toHaveLength(1)
    })
  })

  describe('deleteConversations（批量删除）', () => {
    const list = () => useChatStore.getState().conversations

    it('逐条结果如实回传：成功的移出清单，失败的保留待重试', async () => {
      mockClient.post.mockResolvedValue({ data: { deleted: [1], failed: [{ id: 2, title: 'B', reason: '会话仍在执行' }] } })
      useChatStore.setState({
        conversations: [
          { id: 1, title: 'A', datasource_id: 1, created_at: '', updated_at: '' },
          { id: 2, title: 'B', datasource_id: 1, created_at: '', updated_at: '' },
        ],
        currentConvId: 2, messages: [{ role: 'user', content: 'keep' }],
      })

      const res = await useChatStore.getState().deleteConversations([1, 2])
      expect(res.deleted).toEqual([1])
      expect(res.failed[0].reason).toBe('会话仍在执行')
      expect(list().map(c => c.id)).toEqual([2])       // 没删掉的必须还在
      expect(useChatStore.getState().currentConvId).toBe(2)   // 当前会话未被删，上下文不动
      expect(useChatStore.getState().messages).toHaveLength(1)
    })

    it('当前会话被批量删掉时回到未保存的新会话（与单条删除同一语义）', async () => {
      mockClient.post.mockResolvedValue({ data: { deleted: [2], failed: [] } })
      useChatStore.setState({
        conversations: [{ id: 2, title: 'B', datasource_id: 1, created_at: '', updated_at: '' }],
        currentConvId: 2, messages: [{ role: 'user', content: 'gone' }],
      })
      await useChatStore.getState().deleteConversations([2])
      expect(useChatStore.getState().currentConvId).toBeNull()
      expect(useChatStore.getState().messages).toEqual([])
    })

    it('整批被拒（超限/网络）= 一条都没删，不得报成功也不动清单', async () => {
      mockClient.post.mockRejectedValue({ response: { status: 400, data: { detail: '一次最多删除 50 个会话' } } })
      useChatStore.setState({
        conversations: [
          { id: 1, title: 'A', datasource_id: 1, created_at: '', updated_at: '' },
          { id: 2, title: 'B', datasource_id: 1, created_at: '', updated_at: '' },
        ],
      })
      const res = await useChatStore.getState().deleteConversations([1, 2])
      expect(res.deleted).toEqual([])
      expect(res.failed).toHaveLength(2)
      expect(res.failed[0].reason).toBe('一次最多删除 50 个会话')
      expect(list()).toHaveLength(2)
    })

    it('未勾选任何会话时不发请求（也不产生“已删除”的空承诺）', async () => {
      const res = await useChatStore.getState().deleteConversations([])
      expect(res).toEqual({ deleted: [], failed: [] })
      expect(mockClient.post).not.toHaveBeenCalled()
    })
  })

  describe('renameConversation', () => {
    it('updates conversation title', async () => {
      mockClient.put.mockResolvedValue({})
      useChatStore.setState({
        conversations: [
          { id: 1, title: 'Old', datasource_id: 1, created_at: '', updated_at: '' },
        ],
      })

      await useChatStore.getState().renameConversation(1, 'New Title')
      expect(useChatStore.getState().conversations[0].title).toBe('New Title')
    })
  })

  describe('setViewMode', () => {
    it('changes view mode for a message', () => {
      useChatStore.setState({
        messages: [
          { role: 'user', content: 'q' },
          { role: 'assistant', content: 'a', viewMode: 'chart' },
        ],
      })

      useChatStore.getState().setViewMode(1, 'table')
      expect(useChatStore.getState().messages[1].viewMode).toBe('table')
    })

    it('handles out-of-bounds index gracefully', () => {
      useChatStore.setState({ messages: [] })
      // Should not throw
      useChatStore.getState().setViewMode(99, 'sql')
    })
  })

  describe('updateMessageFeedback', () => {
    it('updates feedback on a message', () => {
      useChatStore.setState({
        messages: [
          { role: 'assistant', content: 'result' },
        ],
        currentConvId: 1,
      })
      mockClient.put.mockResolvedValue({})

      useChatStore.getState().updateMessageFeedback(0, 'up')
      expect(useChatStore.getState().messages[0].feedback).toBe('up')
    })

    it('includes expected_table for negative feedback', () => {
      useChatStore.setState({
        messages: [{ role: 'assistant', content: 'result' }],
        currentConvId: 1,
      })
      mockClient.put.mockResolvedValue({})

      useChatStore.getState().updateMessageFeedback(0, 'down', 't_user')
      expect(useChatStore.getState().messages[0].feedback).toBe('down')
      expect(useChatStore.getState().messages[0].expected_table).toBe('t_user')
    })
  })

  describe('clear', () => {
    it('擦除当前会话消息但保留会话（不新开窗口）', () => {
      useChatStore.setState({
        messages: [{ role: 'user', content: 'test' }],
        currentConvId: 1,
        loading: true,
        loadingStep: 'processing',
      })

      useChatStore.getState().clear()
      expect(useChatStore.getState().messages).toEqual([])
      // 清空只擦历史，不脱离当前会话：currentConvId 必须保留（否则下一句会懒建新会话）
      expect(useChatStore.getState().currentConvId).toBe(1)
      expect(useChatStore.getState().loading).toBe(false)
      expect(useChatStore.getState().loadingStep).toBe('')
    })
  })

  describe('AS-BOT 会话隔离', () => {
    it('切换 AS-BOT 时清空当前会话并取消执行', () => {
      const abort = vi.fn()
      useChatStore.setState({ currentConvId: 12, selectedAsBotKey: 'chatbi', messages: [{ role: 'user', content: '私有上下文' }],
        abortController: { abort } as any, capabilities: { tools: [], version: 'old', empty: true } })
      useChatStore.getState().setSelectedAsBotKey('other')
      expect(abort).toHaveBeenCalledOnce()
      expect(useChatStore.getState().currentConvId).toBeNull()
      expect(useChatStore.getState().messages).toEqual([])
      expect(useChatStore.getState().capabilities).toBeNull()
    })

    it('打开未绑定 AS-BOT 的历史会话后选择 AS-BOT 仅绑定, 不清空消息', () => {
      useChatStore.setState({ currentConvId: 12, selectedAsBotKey: null,
        messages: [{ role: 'user', content: '历史消息' }, { role: 'assistant', content: '回答' }] })
      useChatStore.getState().setSelectedAsBotKey('chatbi')
      const s = useChatStore.getState()
      expect(s.selectedAsBotKey).toBe('chatbi')
      expect(s.currentConvId).toBe(12)          // 仍停留在该历史会话
      expect(s.messages).toHaveLength(2)         // 消息未被清空
    })

    it('选择与当前相同的 AS-BOT 不触发任何重置', () => {
      useChatStore.setState({ currentConvId: 12, selectedAsBotKey: 'chatbi',
        messages: [{ role: 'user', content: '历史消息' }] })
      useChatStore.getState().setSelectedAsBotKey('chatbi')
      const s = useChatStore.getState()
      expect(s.currentConvId).toBe(12)
      expect(s.messages).toHaveLength(1)
    })

    it('切换工作空间不会继承旧会话', () => {
      useChatStore.setState({ currentConvId: 12, selectedWorkspaceId: 1 })
      useChatStore.getState().setSelectedWorkspaceId(2)
      expect(useChatStore.getState().currentConvId).toBeNull()
      expect(useChatStore.getState().selectedWorkspaceId).toBe(2)
    })

    it('恢复会话以服务端工作空间和 AS-BOT 为准，不接管 SDK 标识', async () => {
      mockClient.get.mockResolvedValue({ data: { messages: [], workspace_id: 7, as_bot_key: 'bound', executor_session_id: 'untrusted' } })
      await useChatStore.getState().switchConversation(20)
      expect(useChatStore.getState().selectedWorkspaceId).toBe(7)
      expect(useChatStore.getState().selectedAsBotKey).toBe('bound')
      expect(useChatStore.getState().executorSessionId).toBeNull()
    })

    it('打开未绑定 AS-BOT 的历史会话时默认选中首个可用 AS-BOT（不留空）', async () => {
      useChatStore.setState({
        selectedWorkspaceId: 3,
        asBots: [
          { as_bot_key: 'chatbi', name: 'chatbi', available: true } as any,
          { as_bot_key: 'nl2sql', name: 'nl2sql', available: true } as any,
        ],
      })
      mockClient.get.mockResolvedValue({ data: { messages: [{ role: 'user', content: '历史' }], workspace_id: 3, as_bot_key: '' } })
      await useChatStore.getState().switchConversation(31)
      const s = useChatStore.getState()
      expect(s.selectedAsBotKey).toBe('chatbi')   // 默认首个可用, 而非空"选择 AS-BOT"
      expect(s.messages).toHaveLength(1)            // 历史消息正常加载
    })

    it('历史会话 AS-BOT 为空时优先默认 is_default 项', async () => {
      useChatStore.setState({
        selectedWorkspaceId: 3,
        asBots: [
          { as_bot_key: 'chatbi', name: 'chatbi', available: true } as any,
          { as_bot_key: 'nl2sql', name: 'nl2sql', available: true, is_default: true } as any,
        ],
      })
      mockClient.get.mockResolvedValue({ data: { messages: [], workspace_id: 3, as_bot_key: null } })
      await useChatStore.getState().switchConversation(32)
      expect(useChatStore.getState().selectedAsBotKey).toBe('nl2sql')
    })

    it('前端保存记录不写 SDK 会话标识', async () => {
      mockClient.put.mockResolvedValue({})
      await saveMessages(20, [{ role: 'user', content: 'hello' }])
      expect(mockClient.put.mock.calls[0][1]).not.toHaveProperty('executor_session_id')
    })

    it('reportable 是服务端读取时重算的展示标记，不回存会话 JSON', async () => {
      mockClient.put.mockResolvedValue({})
      await saveMessages(21, [
        { role: 'assistant', content: '已记住偏好', reportable: false, reportable_reason: '不是分析结果' },
      ])
      const stored = (mockClient.put.mock.calls[0][1] as any).messages[0]
      expect(stored).not.toHaveProperty('reportable')
      expect(stored).not.toHaveProperty('reportable_reason')
      expect(stored.content).toBe('已记住偏好')
    })

    it('详情页分页读：首屏只请求最近一页并落下游标', async () => {
      useChatStore.setState({ messageBaseSeq: 0, messageTotal: 0, hasMoreEarlier: false })
      mockClient.get.mockResolvedValueOnce({
        data: { messages: [{ role: 'user', content: 'q7' }, { role: 'assistant', content: 'a7' }],
                oldest_seq: 6, message_total: 20, has_more_earlier: true },
      })
      await useChatStore.getState().switchConversation(44)
      expect(mockClient.get.mock.calls[0][1]).toEqual({ params: { msg_limit: 60 } })
      const s = useChatStore.getState()
      expect(s.messageBaseSeq).toBe(6)
      expect(s.messageTotal).toBe(20)
      expect(s.hasMoreEarlier).toBe(true)
    })

    it('往前翻页：prepend 旧消息并后移写回起点（不重不漏）', async () => {
      useChatStore.setState({
        currentConvId: 44,
        messages: [{ role: 'user', content: 'q7' } as any],
        messageBaseSeq: 6, messageTotal: 10, hasMoreEarlier: true, loadingEarlier: false,
      })
      mockClient.get.mockResolvedValueOnce({
        data: { messages: [{ role: 'user', content: 'q5' }, { role: 'assistant', content: 'a5' }],
                oldest_seq: 4, message_total: 10, has_more_earlier: true },
      })
      await useChatStore.getState().loadEarlierMessages()
      expect(mockClient.get.mock.calls[0][1])
        .toEqual({ params: { msg_limit: 60, before_seq: 6 } })
      const s = useChatStore.getState()
      expect(s.messages.map(m => m.content)).toEqual(['q5', 'a5', 'q7'])
      expect(s.messageBaseSeq).toBe(4)
    })

    it('分页窗口写回必须带起点：否则服务端会把没加载的更早消息删掉', async () => {
      useChatStore.setState({ messageBaseSeq: 6, messageTotal: 10, hasMoreEarlier: true })
      mockClient.put.mockResolvedValueOnce({})
      await saveMessages(44, [{ role: 'user', content: 'q7' }])
      expect((mockClient.put.mock.calls[0][1] as any).message_base_seq).toBe(6)
    })

    it('整份历史（未分页）写回不带上点，保持旧口径', async () => {
      useChatStore.setState({ messageBaseSeq: 0, hasMoreEarlier: false })
      mockClient.put.mockResolvedValueOnce({})
      await saveMessages(44, [{ role: 'user', content: 'q0' }])
      expect((mockClient.put.mock.calls[0][1] as any).message_base_seq).toBeUndefined()
    })

    it('窗口过期（服务端拒写）：重拉会话并告知用户，不假装保存成功', async () => {
      useChatStore.setState({ currentConvId: 44, messageBaseSeq: 60 })
      mockClient.put.mockRejectedValueOnce({
        response: { status: 422,
          data: { detail: '会话历史已变化（本地窗口起点 60 超出服务端 2 条），请重新打开会话后再保存' } } },
      )
      mockClient.get.mockResolvedValueOnce({
        data: { messages: [{ role: 'user', content: 'q0' }], oldest_seq: 0,
                message_total: 1, has_more_earlier: false },
      })
      const ok = await saveMessages(44, [{ role: 'user', content: 'q7' }])
      expect(ok).toBe(false)
      expect(useChatStore.getState().messageBaseSeq).toBe(0)
      expect(toast.error).toHaveBeenCalled()
    })
  })

  describe('异步上下文隔离', () => {
    it('旧工作空间的权限查询失败不会清除当前 AS-BOT', async () => {
      let reject!: (reason: unknown) => void
      mockClient.get.mockReturnValueOnce(new Promise((_, r) => { reject = r }))
      const loading = useChatStore.getState().loadAsBots(1)
      useChatStore.setState({ selectedWorkspaceId: 2, selectedAsBotKey: 'keep' })
      reject(new Error('旧请求失败'))
      await loading
      expect(useChatStore.getState().selectedAsBotKey).toBe('keep')
    })

    it('创建会话期间切换 AS-BOT 不会接管迟到会话', async () => {
      let resolve!: (result: any) => void
      mockClient.post.mockReturnValueOnce(new Promise(r => { resolve = r }))
      const creating = useChatStore.getState().createConversation()
      useChatStore.getState().setSelectedAsBotKey('new')
      resolve({ data: { id: 45 } })
      await expect(creating).rejects.toThrow('上下文已改变')
      expect(useChatStore.getState().currentConvId).toBeNull()
    })

    it('旧请求异常不会关闭新会话的加载状态', async () => {
      let reject!: (reason: unknown) => void
      vi.stubGlobal('fetch', vi.fn(() => new Promise((_, r) => { reject = r })))
      try {
        useChatStore.setState({ currentConvId: 1 })
        const sending = useChatStore.getState().sendMessage('hi')
        const next = new AbortController()
        useChatStore.setState({ currentConvId: 2, loading: true, abortController: next,
          messages: [{ role: 'user', content: 'new' }] })
        reject(new DOMException('取消', 'AbortError'))
        await sending
        expect(useChatStore.getState().abortController).toBe(next)
        expect(useChatStore.getState().loading).toBe(true)
        expect(useChatStore.getState().messages[0].content).toBe('new')
      } finally { vi.unstubAllGlobals() }
    })
  })

  describe('AS-BOT 会话隔离', () => {
    beforeEach(() => {
      // 侧边 bot 的 Studio 表面 key 由 loadStudioAccess 解析；单测直接给定，避免每个用例再打一次清单接口
      useAsBotStore.setState({ conversationId: null, loading: false, abortController: null, messages: [], conversations: [], studioAsBotKey: 'studio', studioAccess: true })
    })

    it('新建会话会取消旧请求', () => {
      const abort = new AbortController()
      useAsBotStore.setState({ conversationId: 4, abortController: abort, loading: true })
      useAsBotStore.getState().newConversation()
      expect(abort.signal.aborted).toBe(true)
      expect(useAsBotStore.getState().conversationId).toBeNull()
    })

    it('建会话失败不进入无持久化执行', async () => {
      mockClient.post.mockRejectedValueOnce(new Error('失败'))
      const fetch = vi.fn()
      vi.stubGlobal('fetch', fetch)
      try {
        await useAsBotStore.getState().sendMessage('hi')
        expect(fetch).not.toHaveBeenCalled()
        const messages = useAsBotStore.getState().messages
        expect(messages[messages.length - 1]?.error).toContain('消息未发送')
      } finally { vi.unstubAllGlobals() }
    })

    it('建会话期间清空不接管迟到响应', async () => {
      let resolve!: (result: any) => void
      mockClient.post.mockReturnValueOnce(new Promise(r => { resolve = r }))
      const fetch = vi.fn()
      vi.stubGlobal('fetch', fetch)
      try {
        const sending = useAsBotStore.getState().sendMessage('hi')
        useAsBotStore.getState().newConversation()
        resolve({ data: { id: 45 } })
        await sending
        expect(useAsBotStore.getState().conversationId).toBeNull()
        expect(useAsBotStore.getState().messages).toEqual([])
        expect(fetch).not.toHaveBeenCalled()
      } finally { vi.unstubAllGlobals() }
    })
  })

  describe('cancelMessage', () => {
    it('aborts the current request', () => {
      const abortFn = vi.fn()
      const controller = { abort: abortFn } as any
      useChatStore.setState({ abortController: controller })

      useChatStore.getState().cancelMessage()
      expect(abortFn).toHaveBeenCalled()
    })

    it('does nothing when no abort controller', () => {
      useChatStore.setState({ abortController: null })
      // Should not throw
      useChatStore.getState().cancelMessage()
    })

    /**
     * 取消只是断开 SSE：后端要先确认在跑的工具任务与 SDK 子进程已收尾才会释放执行权。
     * 旧实现 abort 完就放开输入框 → 下一句必 409（用户体感“停止没生效”）。
     */
    it('释放执行权前保持 stopping，并轮询只读状态接口', async () => {
      const abortFn = vi.fn()
      useChatStore.setState({ abortController: { abort: abortFn } as any, currentConvId: 55, stopping: false })
      mockClient.get.mockResolvedValue({ data: { status: 'idle', busy: false, can_send: true } } as any)

      useChatStore.getState().cancelMessage()
      expect(abortFn).toHaveBeenCalled()
      expect(useChatStore.getState().stopping).toBe(true)   // 断连≠已停，先锁住发送

      await vi.waitFor(() => expect(useChatStore.getState().stopping).toBe(false))
      expect(mockClient.get).toHaveBeenCalledWith('/pipeline/send/status', { params: { conversation_id: 55 } })
      expect(toast.error).not.toHaveBeenCalled()
    })

    it('stopping 期间不得发送（不再发请求，并给出可见提示）', async () => {
      const fetchSpy = vi.fn()
      vi.stubGlobal('fetch', fetchSpy)
      try {
        useChatStore.setState({ loading: false, stopping: true })
        await useChatStore.getState().sendMessage('再 check 一下权限')
        expect(fetchSpy).not.toHaveBeenCalled()
        expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('正在停止'), expect.anything())
      } finally {
        vi.unstubAllGlobals()
        useChatStore.setState({ stopping: false })
      }
    })

    it('超时仍未确认停止时如实报错，不假装成功', async () => {
      vi.useFakeTimers()
      try {
        useChatStore.setState({ currentConvId: 66, stopping: false })
        mockClient.get.mockResolvedValue({ data: { status: 'running', busy: true, can_send: false } } as any)
        const pending = useChatStore.getState().waitForExecutionRelease(66)
        await vi.advanceTimersByTimeAsync(125_000)
        await pending
        expect(useChatStore.getState().stopping).toBe(false)
        expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('仍未确认停止'), expect.anything())
      } finally {
        vi.useRealTimers()
        vi.clearAllMocks()
      }
    })

    it('状态查询失败不等于已停止（按未确认提示）', async () => {
      useChatStore.setState({ currentConvId: 77, stopping: false })
      mockClient.get.mockRejectedValue(new Error('network down'))
      await useChatStore.getState().waitForExecutionRelease(77)
      expect(useChatStore.getState().stopping).toBe(false)
      expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('无法确认'), expect.anything())
    })

    it('用户已切走会话时静默收尾，不弹提示打断新上下文', async () => {
      vi.useFakeTimers()
      try {
        useChatStore.setState({ currentConvId: 88, stopping: false })
        mockClient.get.mockResolvedValue({ data: { status: 'running', busy: true } } as any)
        const pending = useChatStore.getState().waitForExecutionRelease(88)
        await vi.advanceTimersByTimeAsync(2_000)
        useChatStore.setState({ currentConvId: 99 })   // 切到另一个会话
        await vi.advanceTimersByTimeAsync(125_000)
        await pending
        expect(useChatStore.getState().stopping).toBe(false)
        expect(toast.error).not.toHaveBeenCalled()
      } finally {
        vi.useRealTimers()
        vi.clearAllMocks()
      }
    })
  })
})

describe('附件粘贴(剪贴板提取与命名)', () => {
  // jsdom 无 DataTransfer 构造器,用只读字段的替身即可覆盖 filesFromClipboard 的读取面
  const fakeClipboard = (opts: { items?: any[]; files?: File[] }): DataTransfer =>
    ({ items: opts.items ?? [], files: opts.files ?? [] }) as unknown as DataTransfer

  it('无名截图按 MIME 补全为「截图_时间戳.png」', () => {
    const shot = new File(['img'], '', { type: 'image/png' })
    const named = ensureUploadName(shot, Date.parse('2026-10-08T12:34:56Z'))
    expect(named.name).toBe('截图_20261008123456.png')
    expect(validateLocalAttachment(named)).toEqual({ category: 'image' })
  })

  it('带扩展名的文件名原样保留', () => {
    const f = new File(['img'], 'paste-test.png', { type: 'image/png' })
    expect(ensureUploadName(f)).toBe(f)
  })

  it('无扩展名文件名按 MIME 补后缀', () => {
    const f = new File(['img'], 'paste', { type: 'image/jpeg' })
    expect(ensureUploadName(f).name).toBe('paste.jpg')
  })

  it('未知 MIME 且无名 → 保留原样交校验显式拒绝(不静默丢弃)', () => {
    const f = new File(['x'], '', { type: 'application/x-unknown' })
    const named = ensureUploadName(f, Date.parse('2026-10-08T12:34:56Z'))
    expect(named.name).toBe('截图_20261008123456')
    const v = validateLocalAttachment(named)
    expect('error' in v && v.error).toContain('不支持的文件类型')
  })

  it('纯文本粘贴返回空数组(走默认粘贴行为)', () => {
    const dt = fakeClipboard({ items: [{ kind: 'string', getAsFile: () => null }] })
    expect(filesFromClipboard(dt)).toEqual([])
  })

  it('剪贴板为 null 返回空数组', () => {
    expect(filesFromClipboard(null)).toEqual([])
  })

  it('截图粘贴(items kind=file)返回补全名的文件', () => {
    const shot = new File(['img'], '', { type: 'image/png' })
    const dt = fakeClipboard({
      items: [{ kind: 'file', type: 'image/png', getAsFile: () => shot }],
      files: [shot],
    })
    const out = filesFromClipboard(dt)
    expect(out).toHaveLength(1) // items 优先,不与 files 重复计数
    expect(out[0].name).toMatch(/^截图_\d{14}\.png$/)
  })

  it('items 不可用时回退 files 提取', () => {
    const f = new File(['img'], 'a.png', { type: 'image/png' })
    const dt = fakeClipboard({ items: [], files: [f] })
    expect(filesFromClipboard(dt).map(x => x.name)).toEqual(['a.png'])
  })
})

/**
 * 回合耗时与中止信息（会话 1783069459151 的归因混乱根源）：
 *   1. 耗时口径以服务端为准 —— 浏览器 Date.now() 与 trace.duration_ms 会差出十几秒，
 *      同一个回合两套数字就没法回答"到底跑满没跑满"；
 *   2. 撞线中止的回合必须把"跑了多久 / 发了多少次工具 / 已产出的正文"留下来并可回放。
 */
describe('回合耗时口径与中止回合信息', () => {
  beforeEach(() => {
    useChatStore.setState({
      currentConvId: 7, messages: [], loading: false, stopping: false,
      abortController: null, pipelineMode: null, selectedDsId: 0, selectedModelId: null,
      selectedWorkspaceId: 0, executorSessionId: null,
    })
    mockClient.put.mockReset()
    mockClient.put.mockResolvedValue({})
  })

  function sse(events: Array<[string, unknown]>) {
    const enc = new TextEncoder()
    const chunks = events.map(([ev, data]) => `event: ${ev}\ndata: ${JSON.stringify(data)}\n\n`)
    let i = 0
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: async () => (i < chunks.length
            ? { done: false, value: enc.encode(chunks[i++]) }
            : { done: true, value: undefined }),
          cancel: async () => {},
        }),
      },
    }
  }

  it('done.stats.elapsed_ms 存在时以服务端口径落库', async () => {
    const fetchMock = vi.fn(async () => sse([
      ['token', { text: '已完成一半分析' }],
      ['done', {
        intent: 'agent', reply: '已完成一半分析', handled_by: 'agent',
        stats: { elapsed_ms: 300283, tool_call_count: 29, queries: 24,
                 timed_out: true, turn_limit_seconds: 300 },
      }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('近一年 app 使用情况')
      const asst = useChatStore.getState().messages.slice(-1)[0]
      expect(asst.elapsed_ms).toBe(300283)
      expect(asst.executionStats?.queries).toBe(24)
      const put = mockClient.put.mock.calls.find(c => String(c[0]).startsWith('/chat/conversations/'))
      const stored = (put![1] as any).messages.find((m: any) => m.role === 'assistant')
      expect(stored.elapsed_ms).toBe(300283)
    } finally { vi.unstubAllGlobals() }
  })

  it('思考模式与 SQL 审批档位随每轮请求上送（默认严谨 + 自动审批）', async () => {
    const fetchMock = vi.fn(async () => sse([
      ['done', { intent: 'agent', reply: '口径如下', handled_by: 'agent' }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    const prev = useChatModeStore.getState()
    try {
      useChatModeStore.setState({ thinkMode: 'rigorous', sqlApproval: 'auto' })
      await useChatStore.getState().sendMessage('活跃客户是什么口径')
      const body = JSON.parse(((fetchMock.mock.calls[0] as any[])[1] as any).body)
      expect(body.chat_mode).toBe('rigorous')
      expect(body.sql_approval).toBe('auto')

      // 用户切档后下一轮就按新档上送：每轮上送、不落会话（刷新回默认档）
      useChatModeStore.getState().setThinkMode('solo')
      useChatModeStore.getState().setSqlApproval('ask')
      await useChatStore.getState().sendMessage('再查一次')
      const body2 = JSON.parse(((fetchMock.mock.calls[1] as any[])[1] as any).body)
      expect(body2.chat_mode).toBe('solo')
      expect(body2.sql_approval).toBe('ask')
    } finally {
      useChatModeStore.setState({ thinkMode: prev.thinkMode, sqlApproval: prev.sqlApproval })
      vi.unstubAllGlobals()
    }
  })

  it('一档都不可用时上送空模式（本轮不指定）而不是静默默认档', async () => {
    const fetchMock = vi.fn(async () => sse([
      ['done', { intent: 'agent', reply: '口径如下', handled_by: 'agent' }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    const prev = useChatModeStore.getState()
    try {
      // 前端在 /slash-options 回来后把档位置空（并显式写原因）：上送必须是空串，
      // 不能替用户挑一个默认档 —— 那等于悄悄替他选了“准确度优先”。
      useChatModeStore.getState().setThinkMode('')
      await useChatStore.getState().sendMessage('活跃客户是什么口径')
      const body = JSON.parse(((fetchMock.mock.calls[0] as any[])[1] as any).body)
      expect(body.chat_mode).toBe('')
    } finally {
      useChatModeStore.setState({ thinkMode: prev.thinkMode, sqlApproval: prev.sqlApproval })
      vi.unstubAllGlobals()
    }
  })

  it('/ 选中的分析场景随请求上送 selected_scenes；没选就不带空字段', async () => {
    const fetchMock = vi.fn(async () => sse([
      ['done', { intent: 'agent', reply: '已按方案回答', handled_by: 'agent' }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('官网最近7天UV怎么样')
      const bare = JSON.parse(((fetchMock.mock.calls[0] as any[])[1] as any).body)
      expect(bare.selected_scenes).toEqual([])     // 没选场景：空数组，不伪造一个

      await useChatStore.getState().sendMessage('再看一下', undefined, undefined, { scenes: ['1001'] })
      const withScene = JSON.parse(((fetchMock.mock.calls[1] as any[])[1] as any).body)
      expect(withScene.selected_scenes).toEqual(['1001'])

      // 轮次上要留痕：不记在消息里，回放看不出“这题按哪个场景做的”，重试也会把场景丢成“没选”
      const lastUser = useChatStore.getState().messages.filter(m => m.role === 'user').slice(-1)[0]
      expect(lastUser.scenes).toEqual(['1001'])

      await useChatStore.getState().retryLastTurn()
      const retried = JSON.parse(((fetchMock.mock.calls[2] as any[])[1] as any).body)
      expect(retried.selected_scenes).toEqual(['1001'])
    } finally { vi.unstubAllGlobals() }
  })

  it('服务端没给耗时时退回本地计时（缺精度但不改结论）', async () => {
    const fetchMock = vi.fn(async () => sse([
      ['done', { intent: 'agent', reply: 'ok', handled_by: 'agent', stats: { tool_call_count: 2 } }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('你好')
      const asst = useChatStore.getState().messages.slice(-1)[0]
      expect(typeof asst.elapsed_ms).toBe('number')
      expect(asst.elapsed_ms).toBeGreaterThanOrEqual(0)
      expect(asst.elapsed_ms).toBeLessThan(300_000)
    } finally { vi.unstubAllGlobals() }
  })

  it('撞线中止：正文保留 + 告警与服务端计数同时落地', async () => {
    const abortText = '执行超时或中断，请检查会话状态；不会自动重放请求（本轮已跑满执行层时长上限 300s 被中止）'
    const fetchMock = vi.fn(async () => sse([
      ['token', { text: '已查得中国、日本站点结果' }],
      ['error', { message: abortText }],
      ['done', {
        intent: 'agent', reply: abortText, error: abortText, handled_by: 'agent',
        warnings: ['本轮工具调用已达上限 20 次，模型基于已完成的 20 次查询给出结论'],
        stats: { elapsed_ms: 300317, tool_call_count: 24, queries: 24, timed_out: true },
        trace_id: 'trace-x', message_uuid: 'muuid-x',
      }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('继续')
      const asst = useChatStore.getState().messages.slice(-1)[0]
      // 已流式输出的正文是用户资产：错误不得把它抹成只剩错误卡
      expect(asst.content).toContain('已查得中国、日本站点结果')
      expect(asst.error).toBe(abortText)
      expect(asst.warnings?.[0]).toContain('已达上限 20 次')
      expect(asst.elapsed_ms).toBe(300317)
      expect(asst.trace_id).toBe('trace-x')
    } finally { vi.unstubAllGlobals() }
  })
})

/**
 * 前置意图漏斗（Intent Gate）在前端的两个硬要求：
 *   1. 拦截回合必须让用户看见"没走模型"——处理方随 done 落到消息上并持久化，
 *      历史回放也带徽章（否则拦截痕迹只在实时流里存在过一次）；
 *   2. 判错了要能救回来——「转深度分析」重发时必须带 force_agent，让服务端绕过分流。
 */
describe('前置意图漏斗（handled_by / force_agent）', () => {
  beforeEach(() => {
    useChatStore.setState({
      currentConvId: 7, messages: [], loading: false, stopping: false,
      abortController: null, pipelineMode: null, selectedDsId: 0, selectedModelId: null,
      selectedWorkspaceId: 0, executorSessionId: null,
    })
    mockClient.put.mockReset()
    mockClient.put.mockResolvedValue({})
  })

  function makeSseResponse(events: Array<[string, unknown]>) {
    const enc = new TextEncoder()
    const chunks = events.map(([ev, data]) => `event: ${ev}\ndata: ${JSON.stringify(data)}\n\n`)
    let i = 0
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: async () => (i < chunks.length
            ? { done: false, value: enc.encode(chunks[i++]) }
            : { done: true, value: undefined }),
          cancel: async () => {},
        }),
      },
    }
  }

  it('done 带 handled_by=intent_gate 时消息落 handledBy/gate 并写进会话记录', async () => {
    const fetchMock = vi.fn(async () => makeSseResponse([
      ['progress', { stage: 'intent_gate', message: '正在回答...', gate: { label: 'social_ack' } }],
      ['token', { text: '你好！' }],
      ['done', {
        intent: 'intent_gate', reply: '你好！有什么数据问题需要我帮忙？',
        handled_by: 'intent_gate',
        gate: { mode: 'enforce', layer: 'L0', label: 'social_ack', reason: '整句由寒暄/应答词构成' },
        stats: { num_turns: 0, tool_call_count: 0, duration_ms: 0 },
      }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('你好')
      const msgs = useChatStore.getState().messages
      const asst = msgs[msgs.length - 1]
      expect(asst.handledBy).toBe('intent_gate')
      expect(asst.gate?.label).toBe('social_ack')
      // 正文不重复公告（可见性由 handledBy 驱动的徽章承担）
      expect(asst.content).not.toContain('未调用模型')

      const put = mockClient.put.mock.calls.find(c => String(c[0]).startsWith('/chat/conversations/'))
      expect(put).toBeTruthy()
      const stored = (put![1] as any).messages.find((m: any) => m.role === 'assistant')
      // 处理方必须能回放：只在今晚可见、明天打开会话就"看不出这条没走模型"= 另一种掩盖
      expect(stored.handledBy).toBe('intent_gate')
      expect(stored.gate.label).toBe('social_ack')
    } finally { vi.unstubAllGlobals() }
  })

  it('走模型的回合 handledBy=agent，前端不加拦截标记', async () => {
    const fetchMock = vi.fn(async () => makeSseResponse([
      ['token', { text: '答案' }],
      ['done', { intent: 'agent', reply: '答案', handled_by: 'agent',
        gate: { mode: 'shadow', layer: 'L0', label: 'social_ack', reason: 'shadow 不改变行为' } }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('你好')
      const asst = useChatStore.getState().messages.slice(-1)[0]
      expect(asst.handledBy).toBe('agent')
      expect(asst.gate?.mode).toBe('shadow')
    } finally { vi.unstubAllGlobals() }
  })

  it('转深度分析：请求体带 force_agent=true（只绕分流，不关护栏）', async () => {
    const fetchMock = vi.fn(async () => makeSseResponse([
      ['done', { intent: 'agent', reply: '深度分析结果', handled_by: 'agent' }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('你好', undefined, undefined, { forceAgent: true })
      const body = JSON.parse((fetchMock.mock.calls[0] as any)[1].body)
      expect(body.force_agent).toBe(true)
      expect(body.question).toBe('你好')
    } finally { vi.unstubAllGlobals() }
  })

  it('普通发送不带 force_agent（默认参与分流判定）', async () => {
    const fetchMock = vi.fn(async () => makeSseResponse([
      ['done', { intent: 'agent', reply: 'ok', handled_by: 'agent' }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('近7天案例数量')
      const body = JSON.parse((fetchMock.mock.calls[0] as any)[1].body)
      expect(body.force_agent).toBe(false)
    } finally { vi.unstubAllGlobals() }
  })

  it('全 0 的执行统计不得被渲染成文本 0（hasModelStats 必须返回布尔）', () => {
    // 前置意图层直答回合 stats 全 0；`a || b || c` 会把数字 0 交给 React 渲染
    expect(hasModelStats({ num_turns: 0, tool_call_count: 0, duration_ms: 0 })).toBe(false)
    expect(hasModelStats(undefined)).toBe(false)
    expect(hasModelStats({ num_turns: 1, tool_call_count: 0, duration_ms: 4700 })).toBe(true)
    expect(hasModelStats({ num_turns: 0, tool_call_count: 2, duration_ms: 0 })).toBe(true)
  })

  it('AS-BOT 面板同口径：handled_by 落消息、force_agent 进请求体', async () => {
    useAsBotStore.setState({ conversationId: 9, messages: [], loading: false, stopping: false,
      abortController: null, studioAsBotKey: 'studio', studioAccess: true })
    const fetchMock = vi.fn(async () => makeSseResponse([
      ['done', {
        intent: 'intent_gate', reply: '我是 ChatBI 分析师。', handled_by: 'intent_gate',
        gate: { mode: 'enforce', layer: 'L1', label: 'capability_probe', reason: '能力询问' },
      }],
    ]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useAsBotStore.getState().sendMessage('你能做什么', { forceAgent: true })
      const body = JSON.parse((fetchMock.mock.calls[0] as any)[1].body)
      expect(body.force_agent).toBe(true)
      const asst = useAsBotStore.getState().messages.slice(-1)[0]
      expect(asst.handledBy).toBe('intent_gate')
      expect(asst.gate?.label).toBe('capability_probe')
    } finally { vi.unstubAllGlobals() }
  })
})

/**
 * 头部控件不得“先弹出又消失”（闪烁）。
 *
 * 真实缺陷：asBots 初始为空被当成“确实没配 AS-BOT”，模型选择器先走执行层兜底
 * 分支渲染，清单回来又因只 1 个模型而隐藏。Chat.tsx 用 asBotsLoaded 门控，
 * 因此本用例只钉住这个区分位的状态迁移（含失败路径也必须定形，不转圈）。
 */
describe('asBotsLoaded — 区分“未加载”与“没配 AS-BOT”', () => {
  // 每条用例自己把区分位归零：同一文件内前序 loadAsBots 会把它置 true，
  // 不归零会让断言依赖用例执行顺序（假阳性/假阴性都可能出现）。
  beforeEach(() => { useChatStore.setState({ asBotsLoaded: false, asBots: [] }) })

  it('初始未加载：为 false，选择器不应占位', () => {
    expect(useChatStore.getState().asBotsLoaded).toBe(false)
  })

  it('清单拉到后置 true（即使只有一个模型，也已完成定形）', async () => {
    useChatStore.setState({ selectedWorkspaceId: 3 })
    mockClient.get.mockResolvedValue({
      data: [{ as_bot_key: 'chatbi', name: 'chatbi', models: ['only-one'], available: true }],
    })
    await useChatStore.getState().loadAsBots(3)
    const s = useChatStore.getState()
    expect(s.asBotsLoaded).toBe(true)
    expect(s.asBots).toHaveLength(1)
  })

  it('加载失败也算定形：不会永远不渲染也不留空位', async () => {
    useChatStore.setState({ selectedWorkspaceId: 3 })
    mockClient.get.mockRejectedValue(new Error('boom'))
    await useChatStore.getState().loadAsBots(3)
    const s = useChatStore.getState()
    expect(s.asBotsLoaded).toBe(true)
    expect(s.asBots).toEqual([])
  })

  it('迟到的旧工作空间响应不得提前置位', async () => {
    useChatStore.setState({ selectedWorkspaceId: 3 })
    mockClient.get.mockImplementation(async () => {
      // 请求返回前用户已切空间 → 本次结果作废，不得把新空间当作“已加载”
      useChatStore.setState({ selectedWorkspaceId: 9 })
      return { data: [{ as_bot_key: 'stale', name: 'stale', models: [], available: true }] }
    })
    await useChatStore.getState().loadAsBots(3)
    expect(useChatStore.getState().asBotsLoaded).toBe(false)
  })
})

/**
 * 中断/失败回合的「已输出内容」保护。
 *
 * 真实缺陷：执行超时后后端发 error + done(带 error)，前端先把 error 事件当异常 throw、
 * 又把 done 的错误分支写成 content: ''，于是用户读到一半的答案整段消失，
 * 气泡里只剩一张「执行超时或中断」错误卡。
 * 契约：错误必须显式暴露（错误卡照旧），但中断前已流式输出的正文必须保留并落库。
 */
describe('中断回合保留已输出内容（不只展示最后的错误）', () => {
  const ERR = '执行超时或中断，请检查会话状态；不会自动重放请求'

  beforeEach(() => {
    useChatStore.setState({
      currentConvId: 11, messages: [], loading: false, stopping: false,
      abortController: null, pipelineMode: null, selectedDsId: 0, selectedModelId: null,
      selectedWorkspaceId: 0, executorSessionId: null,
    })
    mockClient.put.mockReset()
    mockClient.put.mockResolvedValue({})
  })

  /** failAfter: 读完前 n 个事件后抛错，模拟连接中断 */
  function makeSse(events: Array<[string, unknown]>, failAfter = Infinity) {
    const enc = new TextEncoder()
    const chunks = events.map(([ev, data]) => `event: ${ev}\ndata: ${JSON.stringify(data)}\n\n`)
    let i = 0
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: async () => {
            if (i >= failAfter) throw new Error('network boom')
            return i < chunks.length
              ? { done: false, value: enc.encode(chunks[i++]) }
              : { done: true, value: undefined }
          },
          cancel: async () => {},
        }),
      },
    }
  }

  function storedAssistant() {
    const put = mockClient.put.mock.calls.find(c => String(c[0]).startsWith('/chat/conversations/'))
    expect(put).toBeTruthy()
    return (put![1] as any).messages.find((m: any) => m.role === 'assistant')
  }

  it('error 事件 + done(带 error)：正文保留，错误卡只补充原因', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => makeSse([
      ['token', { text: '根据案例数据，' }],
      ['token', { text: '近 7 天共 128 单…' }],
      ['error', { message: ERR }],
      ['done', { intent: 'agent', reply: ERR, error: ERR, handled_by: 'agent',
        tool_calls: [{ step: 1, tool: 'execute_sql' }] }],
    ])))
    try {
      await useChatStore.getState().sendMessage('近7天案例数量')
      const asst = useChatStore.getState().messages.slice(-1)[0]
      expect(asst.content).toBe('根据案例数据，近 7 天共 128 单…')
      expect(asst.error).toContain(ERR)
      // 错误文案不再以「正常回答」的身份重复承载
      expect(asst.reply).toBeUndefined()
      // done 的元信息不能因为提前 throw 而丢
      expect(asst.handledBy).toBe('agent')
      expect(asst.tool_calls).toHaveLength(1)

      const stored = storedAssistant()
      expect(stored.content).toBe('根据案例数据，近 7 天共 128 单…')
      expect(stored.error).toContain(ERR)
    } finally { vi.unstubAllGlobals() }
  })

  it('流未正常结束（无 done）：已输出正文保留且错误照说', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => makeSse([
      ['token', { text: '前半段答案' }],
    ])))
    try {
      await useChatStore.getState().sendMessage('讲个长故事')
      const asst = useChatStore.getState().messages.slice(-1)[0]
      expect(asst.content).toBe('前半段答案')
      expect(asst.error).toContain('未收到完成事件')
      expect(storedAssistant().content).toBe('前半段答案')
    } finally { vi.unstubAllGlobals() }
  })

  it('读流报异常：合并进已有流式气泡，不重写成空壳', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => makeSse([
      ['token', { text: '已经写出来的结论' }],
      ['progress', { stage: 'tool', message: '正在执行查询' }],
    ], 1)))
    try {
      await useChatStore.getState().sendMessage('继续')
      const msgs = useChatStore.getState().messages
      const asst = msgs[msgs.length - 1]
      expect(asst.role).toBe('assistant')
      expect(asst.content).toBe('已经写出来的结论')
      expect(asst.error).toContain('network boom')
      // 不新增第二个空 assistant 气泡
      expect(msgs.filter(m => m.role === 'assistant')).toHaveLength(1)
      expect(storedAssistant().content).toBe('已经写出来的结论')
    } finally { vi.unstubAllGlobals() }
  })

  it('AS-BOT 面板同口径：done 带 error 不清空正文', async () => {
    useAsBotStore.setState({ conversationId: 12, messages: [], loading: false,
      stopping: false, abortController: null, studioAsBotKey: 'studio', studioAccess: true })
    vi.stubGlobal('fetch', vi.fn(async () => makeSse([
      ['token', { text: '系统当前有 3 个数据源' }],
      ['done', { intent: 'agent', reply: ERR, error: ERR, handled_by: 'agent' }],
    ])))
    try {
      await useAsBotStore.getState().sendMessage('现在有几个数据源')
      const asst = useAsBotStore.getState().messages.slice(-1)[0]
      expect(asst.content).toBe('系统当前有 3 个数据源')
      expect(asst.error).toContain(ERR)
    } finally { vi.unstubAllGlobals() }
  })
})

/**
 * 上下文进度条 + 并发排队/模型繁忙在前端的硬要求：
 *   1. 占用数字只反映服务端采集值，读不到时说"读不到"而不是 0%；
 *   2. 排队位置/重试次数要看得见（loadingStep 与 capacity 同源，不再只显示"正在思考"）；
 *   3. 繁忙类失败要留下可操作痕迹：分类落消息、问题回填草稿、给"重试本轮"依据；
 *   4. 任务进行中不许压缩（服务端权威 + 前端先拦一层）。
 */
describe('上下文占用与并发排队可见性', () => {
  beforeEach(() => {
    useChatStore.setState({
      currentConvId: 7, messages: [], loading: false, stopping: false,
      abortController: null, pipelineMode: null, selectedDsId: 0, selectedModelId: null,
      selectedWorkspaceId: 0, executorSessionId: null,
      contextUsage: null, contextCompacting: false, compacting: false,
      capacity: { phase: 'idle' }, draftRestore: null,
    })
    mockClient.put.mockReset()
    mockClient.put.mockResolvedValue({})
    mockClient.get.mockReset()
    mockClient.post.mockReset()
  })

  function makeSse(events: Array<[string, unknown]>) {
    const enc = new TextEncoder()
    const chunks = events.map(([ev, data]) => `event: ${ev}\ndata: ${JSON.stringify(data)}\n\n`)
    let i = 0
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: async () => (i < chunks.length
            ? { done: false, value: enc.encode(chunks[i++]) }
            : { done: true, value: undefined }),
          cancel: async () => {},
        }),
      },
    }
  }

  it('capacity 事件驱动排队状态与进度文案，回合结束回到 idle', async () => {
    const seen: Array<{ phase: string; step: string }> = []
    vi.stubGlobal('fetch', vi.fn(async () => makeSse([
      ['capacity', { event: 'queued', position: 3, limit: 6, estimated_wait_s: 42 }],
      ['capacity', { event: 'started', waited_ms: 41800 }],
      ['token', { text: '答案' }],
      ['done', { intent: 'agent', reply: '答案', handled_by: 'agent' }],
    ])))
    try {
      const un = useChatStore.subscribe(s => {
        if (s.capacity.phase === 'queued') seen.push({ phase: 'queued', step: s.loadingStep })
      })
      await useChatStore.getState().sendMessage('近一月订单量')
      un()
      expect(seen[0]).toEqual({ phase: 'queued', step: '当前使用人数较多，你在第 3 位，预计约 42 秒' })
      const st = useChatStore.getState()
      expect(st.capacity.phase).toBe('idle')
      expect(st.messages.slice(-1)[0].content).toBe('答案')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('context=compacting 期间进度条进"压缩中"，done 后落占用并复位', async () => {
    let compactingSeen = false
    vi.stubGlobal('fetch', vi.fn(async () => makeSse([
      ['context', { event: 'compacting', trigger: 'auto' }],
      ['context', { event: 'compacted', trigger: 'auto', summary_chars: 1200 }],
      ['done', { intent: 'agent', reply: '好', handled_by: 'agent',
                 context_usage: { used_percentage: 31, threshold_percentage: 80,
                                  categories: [{ type: 'messages', label: '对话消息', percentage: 20 }] } }],
    ])))
    try {
      const un = useChatStore.subscribe(s => { if (s.contextCompacting) compactingSeen = true })
      await useChatStore.getState().sendMessage('继续')
      un()
      expect(compactingSeen).toBe(true)
      const st = useChatStore.getState()
      expect(st.contextCompacting).toBe(false)
      expect(st.contextUsage?.available).toBe(true)
      expect(st.contextUsage?.used_percentage).toBe(31)
    } finally { vi.unstubAllGlobals() }
  })

  it('提供商繁忙：分类落消息、重试实况可见、问题留成草稿', async () => {
    const busyText = '模型服务当前繁忙，本轮未能完成。请稍后重试，或切换模型后再问。'
    vi.stubGlobal('fetch', vi.fn(async () => makeSse([
      ['capacity', { event: 'retrying', attempt: 2, max_attempts: 2, wait_s: 8, reason: '模型服务繁忙' }],
      ['error', { message: busyText, error_kind: 'provider_busy', retryable: true }],
      ['done', { intent: 'agent', reply: busyText, error: busyText, handled_by: 'agent',
                 error_kind: 'provider_busy', retryable: true, retry_after_s: 8,
                 stats: { retry_attempts: 2 } }],
    ])))
    try {
      await useChatStore.getState().sendMessage('把上月的退款率算一下')
      const st = useChatStore.getState()
      const asst = st.messages.slice(-1)[0]
      expect(asst.errorKind).toBe('provider_busy')
      expect(asst.retryable).toBe(true)
      expect(asst.executionStats?.retry_attempts).toBe(2)
      // 耗尽态：提示条要拿它渲染"重试本轮/切换模型"
      expect(st.capacity.phase).toBe('exhausted')
      // 输入不丢：问题回到草稿
      expect(st.draftRestore?.question).toBe('把上月的退款率算一下')
      expect(st.contextCompacting).toBe(false)
    } finally { vi.unstubAllGlobals() }
  })

  it('草稿是一次性的：消费后不再重复回填', async () => {
    useChatStore.setState({ draftRestore: { question: '旧问题', attachments: [] } })
    expect(useChatStore.getState().consumeDraftRestore()?.question).toBe('旧问题')
    expect(useChatStore.getState().consumeDraftRestore()).toBeNull()
  })

  it('重试本轮：摘掉待重试那一轮后原样重发（不出现两条同一提问，history 不带失败轮）', async () => {
    useChatStore.setState({
      messages: [
        { role: 'user', content: '第一轮问题' },
        { role: 'assistant', content: '第一轮答案' },
        { role: 'user', content: '繁忙那轮问题' },
        { role: 'assistant', content: '', error: '模型服务繁忙', errorKind: 'provider_busy',
          question: '繁忙那轮问题' },
      ] as any,
      draftRestore: { question: '繁忙那轮问题', attachments: [] },
    })
    let sentBody: any = null
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: any) => {
      sentBody = JSON.parse(init.body)
      return makeSse([['done', { intent: 'agent', reply: '重试后的答案', handled_by: 'agent' }]])
    }))
    try {
      await useChatStore.getState().retryLastTurn()
      const st = useChatStore.getState()
      const users = st.messages.filter(m => m.role === 'user').map(m => m.content)
      expect(users).toEqual(['第一轮问题', '繁忙那轮问题'])
      expect(st.messages.slice(-1)[0].content).toBe('重试后的答案')
      // 历史按原样带上：只到第一轮为止，不重复携带待重试的那句
      expect(sentBody.question).toBe('繁忙那轮问题')
      expect(sentBody.history.map((h: any) => h.content)).toEqual(['第一轮问题', '第一轮答案'])
      expect(st.draftRestore).toBeNull()
    } finally { vi.unstubAllGlobals() }
  })

  it('占用读取失败：available=false 且带原因，不回 0%', async () => {
    mockClient.get.mockRejectedValue({ response: { data: { detail: '上下文占用读取失败' } } })
    await useChatStore.getState().loadContextUsage(7)
    const usage = useChatStore.getState().contextUsage
    expect(usage?.available).toBe(false)
    expect(usage?.used_percentage).toBeNull()
    expect(usage?.reason).toBe('上下文占用读取失败')
  })

  it('本轮任务进行中不允许手动压缩（服务端仍是权威，这里先拦一层）', async () => {
    useChatStore.setState({ loading: true })
    await expect(useChatStore.getState().compactContext())
      .rejects.toThrow('本轮任务进行中，等它结束或先停止后再压缩')
    expect(mockClient.post).not.toHaveBeenCalled()
  })

  it('压缩成功：用回执立刻更新占用与阈值', async () => {
    useChatStore.setState({
      loading: false,
      contextUsage: { available: true, used_percentage: 84, threshold_percentage: 80,
                      categories: [], compact_count: 1 },
    })
    mockClient.post.mockResolvedValue({
      data: { before_percentage: 84, after_percentage: 23, saved_percentage: 61, compact_count: 2 },
    })
    mockClient.get.mockResolvedValue({ data: { available: true, used_percentage: 23,
      threshold_percentage: 80, categories: [], compact_count: 2 } })
    const result = await useChatStore.getState().compactContext()
    expect(result?.saved_percentage).toBe(61)
    const usage = useChatStore.getState().contextUsage
    expect(usage?.used_percentage).toBe(23)
    expect(usage?.compact_count).toBe(2)
  })
})

describe('deleteTurn（删除一轮问答）', () => {
  const TURN = [
    { role: 'user', content: '第一问' }, { role: 'assistant', content: '第一答' },
    { role: 'user', content: '第二问' }, { role: 'assistant', content: '第二答' },
  ] as ChatMessage[];

  it('删除首轮会连同它的回答一起删，并把剩余历史落库', async () => {
    useChatStore.setState({ messages: TURN, currentConvId: 7, loading: false, stopping: false });
    mockClient.put.mockResolvedValue({ data: {} });
    const ok = await useChatStore.getState().deleteTurn(0);
    expect(ok).toBe(true);
    expect(useChatStore.getState().messages.map(m => m.content)).toEqual(['第二问', '第二答']);
    const [url, body] = mockClient.put.mock.calls[0];
    expect(url).toBe('/chat/conversations/7');
    expect((body as any).messages.map((m: any) => m.content)).toEqual(['第二问', '第二答']);
  });

  it('会话进行中拒绝删除并提示先停止（不发请求）', async () => {
    useChatStore.setState({ messages: TURN, currentConvId: 7, loading: true });
    mockClient.put.mockClear();
    const ok = await useChatStore.getState().deleteTurn(0);
    expect(ok).toBe(false);
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('请先停止'), expect.anything());
    expect(mockClient.put).not.toHaveBeenCalled();
  });

  it('删到空走 clear()：PUT messages=[] 让服务端一并重置模型上下文', async () => {
    useChatStore.setState({ messages: TURN.slice(0, 2), currentConvId: 7, loading: false, stopping: false });
    mockClient.put.mockResolvedValue({ data: {} });
    const ok = await useChatStore.getState().deleteTurn(0);
    expect(ok).toBe(true);
    expect(mockClient.put).toHaveBeenCalledWith('/chat/conversations/7', { messages: [] });
    expect(useChatStore.getState().messages).toEqual([]);
  });

  it('落库失败返回 false（调用方不得报“已删除”）', async () => {
    useChatStore.setState({ messages: TURN, currentConvId: 7, loading: false, stopping: false });
    mockClient.put.mockRejectedValue(new Error('boom'));
    expect(await useChatStore.getState().deleteTurn(0)).toBe(false);
  });

  it('只能删用户提问：对 AI 回答下标报错而不静默删错东西', async () => {
    useChatStore.setState({ messages: TURN, currentConvId: 7, loading: false, stopping: false });
    mockClient.put.mockClear();
    expect(await useChatStore.getState().deleteTurn(1)).toBe(false);
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('只能删除你自己的提问'), expect.anything());
    expect(mockClient.put).not.toHaveBeenCalled();
  });
})

/**
 * 审批结果**不是用户输入**（用户拍板）：回灌走系统事件通道。
 *
 * 三条不变量：
 * 1. 审批后**不新增用户气泡** —— 新增的是 `role='system'` 的系统提示条；
 * 2. 请求体里 `question` 为空、事件正文在 `system_event`（服务端注入回合提示词的
 *    「系统事件」段，不占「用户问题」槽位）；
 * 3. 系统提示条只放可读摘要，**不含**服务端 followup 的原始预览 JSON，也不进 history
 *    （否则模型会把它当成用户说过的话）。
 */
describe('SQL 审批结果作为系统事件回灌（不做用户输入）', () => {
  function sse(events: Array<[string, unknown]>) {
    const enc = new TextEncoder()
    const chunks = events.map(([ev, data]) => `event: ${ev}\ndata: ${JSON.stringify(data)}\n\n`)
    let i = 0
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: async () => (i < chunks.length
            ? { done: false, value: enc.encode(chunks[i++]) }
            : { done: true, value: undefined }),
          cancel: async () => {},
        }),
      },
    }
  }

  const PENDING: ChatMessage[] = [
    { role: 'user', content: '近30天订单数' },
    { role: 'assistant', content: '有一条 SQL 待你确认',
      pendingApproval: { approval_id: 5, digest: 'd1', verdict: 'warn' } },
  ]

  beforeEach(() => {
    useChatStore.setState({
      currentConvId: 7, messages: PENDING.map(m => ({ ...m })),
      loading: false, stopping: false, abortController: null,
      pipelineMode: null, selectedDsId: 0, selectedModelId: null,
      selectedWorkspaceId: 0, executorSessionId: null,
    })
    mockClient.post.mockReset()
    mockClient.put.mockReset()
    mockClient.put.mockResolvedValue({ data: {} })
  })

  it('批准后不新增用户气泡，事件走 system_event 且 question 为空', async () => {
    mockClient.post.mockResolvedValue({ data: {
      status: 'executed', id: 5, verdict: 'ok', row_count: 12, columns: ['a'],
      truncated: false, result_file: 'sql-approvals/approval-5.csv', result_file_error: '',
      followup: '〔SQL 审批结果〕审批单 #5 已由用户批准并执行完成。\n- 前 1 行预览：\n```json\n[{"a":1}]\n```',
    } })
    const fetchMock = vi.fn(async () => sse([['done', { intent: 'agent', reply: '结果如下', handled_by: 'agent' }]]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().decideSqlApproval(5, 'approve', 'd1')
      const msgs = useChatStore.getState().messages
      // 1. 不新增用户气泡
      expect(msgs.filter(m => m.role === 'user')).toHaveLength(1)
      // 2. 新增的是系统提示条，且只放摘要（不含 followup 原始预览）
      const sys = msgs.find(m => m.role === 'system')
      expect(sys).toBeDefined()
      expect(sys!.content).toContain('12')
      expect(sys!.content).not.toContain('〔SQL 审批结果〕')
      expect(sys!.content).not.toContain('```json')
      // 审批卡已清
      expect(msgs.some(m => m.pendingApproval)).toBe(false)
      // 3. 请求体：问题槽位为空，事件正文在 system_event
      const body = JSON.parse(((fetchMock.mock.calls[0] as any[])[1] as any).body)
      expect(body.question).toBe('')
      expect(body.system_event).toContain('〔SQL 审批结果〕')
    } finally { vi.unstubAllGlobals() }
  })

  it('拒绝后同样走系统事件通道（不变成一条用户提问）', async () => {
    mockClient.post.mockResolvedValue({ data: {
      status: 'rejected', id: 5,
      followup: '〔SQL 审批结果〕审批单 #5 已被用户**拒绝执行**。',
    } })
    const fetchMock = vi.fn(async () => sse([['done', { intent: 'agent', reply: '好的，换个方案', handled_by: 'agent' }]]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().decideSqlApproval(5, 'reject', 'd1')
      const msgs = useChatStore.getState().messages
      expect(msgs.filter(m => m.role === 'user')).toHaveLength(1)
      expect(msgs.find(m => m.role === 'system')?.content).toContain('拒绝')
      const body = JSON.parse(((fetchMock.mock.calls[0] as any[])[1] as any).body)
      expect(body.question).toBe('')
      expect(body.system_event).toContain('拒绝执行')
    } finally { vi.unstubAllGlobals() }
  })

  it('系统提示条不进 history（模型只从系统事件段看到事件正文）', async () => {
    useChatStore.setState({ messages: [
      { role: 'user', content: '近30天订单数' },
      { role: 'assistant', content: '有一条 SQL 待你确认' },
      { role: 'system', content: 'SQL 审批已通过并执行完成（返回 12 行）' },
    ] as ChatMessage[] })
    const fetchMock = vi.fn(async () => sse([['done', { intent: 'agent', reply: '好', handled_by: 'agent' }]]))
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('再帮我看看趋势')
      const body = JSON.parse(((fetchMock.mock.calls[0] as any[])[1] as any).body)
      expect(body.history.map((h: any) => h.role)).toEqual(['user', 'assistant'])
      // 普通提问不带 system_event（不是系统事件回合）
      expect(body.system_event).toBeUndefined()
    } finally { vi.unstubAllGlobals() }
  })

  it('没有会话时拒绝发系统事件（不凭空建一个没有用户提问的空会话）', async () => {
    useChatStore.setState({ currentConvId: null, messages: [] })
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    try {
      await useChatStore.getState().sendMessage('', undefined, undefined, {
        systemEvent: '〔SQL 审批结果〕…', systemNote: '已执行',
      })
      expect(toast.error).toHaveBeenCalled()
      expect(fetchMock).not.toHaveBeenCalled()
      expect(useChatStore.getState().messages).toEqual([])
    } finally { vi.unstubAllGlobals() }
  })
});
