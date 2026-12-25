// Studio 模式下面板口径的**页面级**契约：`/` 换能力项、`@` 变两段式目标选择。
//
// 锁四件事（用户口径）：
// 1. Studio 下 `/` **不再有「场景」「定时任务」**，换成服务端实时裁剪出的「能力」栏；
//    问数模式保持原样（场景/技能/定时任务/指令），两套口径不得互相串味。
// 2. 被权限裁掉的能力数要如实提示（不静默少返）。
// 3. Studio 下 `@` 是**目标资源**两段式：先出类型菜单 → 选定类型后必须输入名称关键字才搜索，
//    **不展开全量**；且不再走文件引用（`/chat/mention-files` 一次都不该打）。
// 4. 选中后目标以 chip 挂在输入卡片上（显示业务名），输入框里的 `@类型 关键字` 片段被摘干净。
import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import Chat from '../Chat'
import { useChatStore, type ChatAsBot } from '../../stores/chatStore'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() } }))

const SLASH_OPTIONS = {
  skills: [{ name: 'data-analysis', display_name: '数据分析师', description: '语义层取数剧本' }],
  tasks: [{ id: 1, name: '每日销售日报', question: '昨天的销售情况', cron_expression: '0 9 * * *' }],
  commands: [{ key: 'create_scheduled_task', label: '创建定时任务', description: '把本轮问题创建为周期执行的任务' }],
  modes: [],
  scenes: [{ key: 'scene-1', name: '留存分析', description: '按注册 cohort 看留存' }],
  scenes_hidden: 0,
  capabilities: [
    { key: 'capability:dashboard.list', label: '列出看板', description: '查看当前可见的看板', read_only: true },
    { key: 'capability:ontology.object.save', label: '保存本体对象', description: '把改动落成草案', read_only: false },
  ],
  capabilities_hidden: 2,
  capabilities_error: '',
}

const KINDS = [
  { kind: 'ontology_model', label: '本体', available: true, reason: '' },
  { kind: 'ontology_object', label: '本体对象', available: true, reason: '' },
  { kind: 'dashboard', label: '看板', available: true, reason: '' },
  { kind: 'dataset', label: '数据集', available: false, reason: '当前角色未授予「dataset:read」权限' },
  { kind: 'knowledge_base', label: '知识库', available: true, reason: '' },
  // 内容条目与知识库清单并存是有意的：`@` 仍可选知识库（存量 chip 不会发送时突然报错）
  { kind: 'content_article', label: '内容条目', available: true, reason: '' },
]

vi.mock('../../api/client', () => ({
  default: {
    get: vi.fn(async (url: string, cfg?: any) => {
      if (url.includes('/chat/slash-options')) return { data: SLASH_OPTIONS }
      if (url.includes('/chat/studio-targets')) {
        const p = cfg?.params || {}
        if (!p.kind) return { data: { kinds: KINDS } }
        return {
          data: {
            kind: p.kind, label: '看板', keyword: p.q,
            items: [{ id: 12, name: '销售总览看板', extra: '按月汇总' }],
            total: 1, truncated: false, notes: [],
          },
        }
      }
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

const QUERY: ChatAsBot = {
  id: 1, as_bot_key: 'analyst', name: 'analyst', display_name: '数据分析师',
  description: '问数', models: [], is_default: true, available: true, grant_source: 'role',
}
const STUDIO: ChatAsBot = {
  id: 99, as_bot_key: 'studio', name: 'studio', display_name: 'Studio 开发模式',
  description: '系统能力', models: [], is_default: false, available: true, grant_source: 'extra',
  chat_surface: 'studio',
}

const setup = (selectedAsBotKey: string) => {
  useChatStore.setState({
    asBots: [QUERY, STUDIO], selectedAsBotKey, asBotsLoaded: true,
    messages: [], currentConvId: null, loading: false, stopping: false,
    selectedWorkspaceId: 0, conversations: [], conversationError: null,
  } as any)
  return render(<MemoryRouter><Chat /></MemoryRouter>)
}

const inputEl = () => (selectedModeIsStudio()
  ? screen.getByPlaceholderText('输入你要交给「Studio 开发模式」的任务…')
  : screen.getByPlaceholderText('输入你的数据查询问题…')) as HTMLInputElement

const selectedModeIsStudio = () => useChatStore.getState().selectedAsBotKey === 'studio'
const studioTargetCalls = () => mockClient.get.mock.calls.filter(c => c[0] === '/chat/studio-targets')
const mentionCalls = () => mockClient.get.mock.calls.filter(c => c[0] === '/chat/mention-files')

describe('Studio 模式的面板口径', () => {
  beforeAll(() => { Element.prototype.scrollIntoView = vi.fn() })

  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
  })

  afterEach(() => { cleanup() })

  it('Studio 下 `/`：出「能力」栏，不再有「场景」「定时任务」，并如实提示被裁掉的能力数', async () => {
    setup('studio')
    fireEvent.change(inputEl(), { target: { value: '/' } })

    await waitFor(() => expect(screen.getByRole('tab', { name: '能力' })).toBeInTheDocument())
    expect(screen.getByRole('tab', { name: '技能' })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '指令' })).toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: '场景' })).not.toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: '定时任务' })).not.toBeInTheDocument()

    // 能力项来自服务端实时清单（不是写死的前端清单）
    expect(screen.getByText('列出看板')).toBeInTheDocument()
    expect(screen.getByText(/另有 2 项能力/)).toBeInTheDocument()
  })

  it('问数下 `/` 保持原样：场景 / 技能 / 定时任务 / 指令，且不列能力项', async () => {
    setup('analyst')
    fireEvent.change(inputEl(), { target: { value: '/' } })

    await waitFor(() => expect(screen.getByRole('tab', { name: '场景' })).toBeInTheDocument())
    expect(screen.getByRole('tab', { name: '定时任务' })).toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: '能力' })).not.toBeInTheDocument()
    expect(screen.queryByText('列出看板')).not.toBeInTheDocument()
  })

  it('Studio 下 `@`：先出类型菜单，不可用类型带原因，且不再检索文件', async () => {
    setup('studio')
    fireEvent.change(inputEl(), { target: { value: '@' } })

    await waitFor(() => expect(screen.getByText('本体对象')).toBeInTheDocument())
    // 本体与本体对象是两种粒度，两个类型都在（对象只是本体的属性之一）
    expect(screen.getByText('本体')).toBeInTheDocument()
    expect(screen.getByText('看板')).toBeInTheDocument()
    // 内容条目是知识库里「允许用户编辑的具体内容」，与知识库清单并存
    expect(screen.getByText('内容条目')).toBeInTheDocument()
    expect(screen.getByText('当前角色未授予「dataset:read」权限')).toBeInTheDocument()
    expect(mentionCalls()).toHaveLength(0)
    expect(studioTargetCalls()).toHaveLength(1)
    expect(studioTargetCalls()[0][1]).toMatchObject({ params: { workspace_id: 0, as_bot_key: 'studio' } })
  })

  it('选定类型后必须输入关键字才搜索（关键字为空既不请求也不列条目）', async () => {
    setup('studio')
    fireEvent.change(inputEl(), { target: { value: '@看板' } })

    await waitFor(() => expect(screen.getByText(/已选「看板」，请输入名称关键字/)).toBeInTheDocument())
    // 只有类型菜单那一次请求，没有带 q 的搜索请求
    expect(studioTargetCalls().filter(c => (c[1] as any)?.params?.q)).toHaveLength(0)
    expect(screen.queryByText('销售总览看板')).not.toBeInTheDocument()
  })

  it('输入关键字后搜索并选中：目标挂成 chip（显示业务名），输入框片段摘干净', async () => {
    setup('studio')
    fireEvent.change(inputEl(), { target: { value: '@看板 销售' } })

    await waitFor(() => expect(screen.getByText('销售总览看板')).toBeInTheDocument(), { timeout: 3000 })
    const searchCall = studioTargetCalls().find(c => (c[1] as any)?.params?.q)
    expect(searchCall?.[1]).toMatchObject({ params: { kind: 'dashboard', q: '销售', as_bot_key: 'studio' } })

    fireEvent.click(screen.getByText('销售总览看板'))

    await waitFor(() => expect(screen.getByText(/销售总览看板/)).toBeInTheDocument())
    expect(inputEl().value).toBe('')                 // `@看板 销售` 片段被摘干净
    expect(screen.queryByText(/已选「看板」/)).not.toBeInTheDocument()   // 面板已收起
    // chip 显示「类型：业务名」，不把裸 id 当名称
    expect(screen.getByTitle('12')).toBeInTheDocument()
  })
})
