// 输入框「思考模式」三档切换器的契约（下拉形态 + 一档一色 + 审批只在 SOLO 出现）。
//
// 用户拍板的口径（改动本文件前必读）：
// 1. 形态 = **下拉切换**（不是水平铺开的分段控件）；
// 2. 三档各自配色（严谨=青 / 探索=琥珀 / SOLO=品红），切档有一次闪光反馈；
// 3. SQL 审批开关**只在 SOLO 档出现**（严谨/探索 运行期硬禁 execute_sql，摆个没用的
//    开关是空承诺），且不加文字提示；
// 4. 档位与可用性全部来自服务端 `/chat/slash-options` 的 modes，前端不写死档位清单；
//    不可用档位置灰 + 标「不可用」，当前档不可用时落到第一个可用档，一档都不可用就
//    置空并显式写原因（不静默降级）。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import Chat from '../Chat'
import { useChatStore, type ChatAsBot } from '../../stores/chatStore'
import { useChatModeStore, THINK_MODE_DEFAULT } from '../../stores/chatModeStore'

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

// 本用例只关心输入框底行的模式切换器，桩掉重型渲染依赖（three.js/图表）保持轻量
vi.mock('../../components/chat/Model3DViewer', () => ({ default: () => null }))
vi.mock('../../components/chat/SessionFilesPanel', () => ({ default: () => null }))
vi.mock('../../components/MarkdownWithCharts', () => ({ default: () => null }))
vi.mock('../../components/ChartPicker', () => ({ default: () => null }))
vi.mock('../../components/DashboardChart', () => ({ CHART_TYPES: [], default: () => null }))

const AS_BOT: ChatAsBot = {
  id: 1, as_bot_key: 'analyst', name: 'analyst', display_name: '数据分析师',
  description: '问数', models: [], is_default: true, available: true, grant_source: 'role',
}

const MODES = [
  { key: 'rigorous', label: '严谨', description: '准确度优先：口径不明确先问清', available: true, reason: '', approval: '' },
  { key: 'explore', label: '探索', description: '均衡：自主选最贴近的口径并回显假设', available: true, reason: '', approval: '' },
  { key: 'solo', label: 'SOLO', description: '自由度优先：可写只读 SQL', available: true, reason: '', approval: 'auto' },
]

const setup = (modes: any[] = MODES) => {
  mockClient.get.mockImplementation((url: string) => {
    if (url === '/chat/slash-options') {
      return Promise.resolve({ data: { skills: [], tasks: [], commands: [], modes, scenes: [], capabilities: [] } }) as any
    }
    if (url === '/chat/as-bots') return Promise.resolve({ data: [AS_BOT] }) as any
    if (url === '/chat/conversations') {
      return Promise.resolve({ data: { items: [], total: 0, limit: 20, offset: 0, has_more: false } }) as any
    }
    return Promise.resolve({ data: [] }) as any
  })
  useChatStore.setState({
    asBots: [AS_BOT], selectedAsBotKey: 'analyst', asBotsLoaded: true,
    messages: [], currentConvId: null, loading: false, stopping: false,
    selectedWorkspaceId: 0, conversations: [],
  } as any)
  return render(<MemoryRouter><Chat /></MemoryRouter>)
}

const trigger = () => screen.getByLabelText('选择思考模式')
const approvalGroup = () => screen.queryByRole('group', { name: 'SQL 审批' })

describe('思考模式三档切换器', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useChatModeStore.setState({ thinkMode: THINK_MODE_DEFAULT, sqlApproval: 'auto' })
  })
  afterEach(() => cleanup())

  it('默认档 = 严谨，胶囊显示档位名且不渲染审批开关（严谨不写 SQL）', async () => {
    setup()

    await waitFor(() => expect(trigger()).toBeInTheDocument())
    expect(trigger()).toHaveTextContent('严谨')
    expect(THINK_MODE_DEFAULT).toBe('rigorous')
    expect(approvalGroup()).toBeNull()
  })

  it('点开是下拉列表：三档各一条 option，只带短标签（整句说明只在 hover title）', async () => {
    setup()
    await waitFor(() => expect(trigger()).toBeInTheDocument())

    fireEvent.click(trigger())

    const options = screen.getAllByRole('option')
    expect(options.map(o => o.textContent)).toEqual([
      expect.stringContaining('严谨'), expect.stringContaining('探索'), expect.stringContaining('SOLO'),
    ])
    expect(options[0]).toHaveAttribute('aria-selected', 'true')
    // 短标签：准确优先 / 均衡 / 自由优先；整句说明只在 title 里
    expect(options[0]).toHaveTextContent('准确优先')
    expect(options[0]).toHaveAttribute('title', MODES[0].description)
    expect(options[0].textContent).not.toContain('口径不明确')
  })

  it('三档配色各不相同（图标色随档位换），切档后触发胶囊换色并闪一下', async () => {
    setup()
    await waitFor(() => expect(trigger()).toBeInTheDocument())
    expect(trigger().className).toContain('border-cyan-500/45')

    fireEvent.click(trigger())
    const iconColors = screen.getAllByRole('option').map(
      o => o.querySelector('svg')?.getAttribute('class') || '')
    expect(iconColors[0]).toContain('text-cyan-500')
    expect(iconColors[1]).toContain('text-amber-500')
    expect(iconColors[2]).toContain('text-fuchsia-500')

    fireEvent.click(screen.getAllByRole('option')[2])

    expect(useChatModeStore.getState().thinkMode).toBe('solo')
    expect(trigger()).toHaveTextContent('SOLO')
    expect(trigger().className).toContain('border-fuchsia-500/45')
    // 切换动画接线：切档瞬间触发一次闪光（380ms 后由定时器收掉）
    expect(trigger().className).toContain('ring-2')
    // 下拉选完即关
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('审批开关只在 SOLO 档出现，且能切「每次询问」', async () => {
    setup()
    await waitFor(() => expect(trigger()).toBeInTheDocument())
    expect(approvalGroup()).toBeNull()

    fireEvent.click(trigger())
    fireEvent.click(screen.getAllByRole('option')[1])
    expect(useChatModeStore.getState().thinkMode).toBe('explore')
    expect(approvalGroup()).toBeNull()

    fireEvent.click(trigger())
    fireEvent.click(screen.getAllByRole('option')[2])

    const group = approvalGroup()!
    expect(group).toBeInTheDocument()
    expect(screen.getByText('自动审批')).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(screen.getByText('每次询问'))
    expect(useChatModeStore.getState().sqlApproval).toBe('ask')
    expect(screen.getByText('每次询问')).toHaveAttribute('aria-pressed', 'true')

    // 切回严谨：审批开关随之消失，不留一个不生效的开关
    fireEvent.click(trigger())
    fireEvent.click(screen.getAllByRole('option')[0])
    expect(approvalGroup()).toBeNull()
  })

  it('不可用档位置灰 + 标「不可用」，当前档不可用时落到第一个可用档', async () => {
    const modes = [
      MODES[0],
      MODES[1],
      { ...MODES[2], available: false, reason: '缺少工具：execute_sql、check_sql' },
    ]
    useChatModeStore.setState({ thinkMode: 'solo', sqlApproval: 'auto' })
    setup(modes)

    // 当前档（SOLO）不可用 → 落到第一个可用档，不静默留在一个会被 403 拒的档上
    await waitFor(() => expect(useChatModeStore.getState().thinkMode).toBe('rigorous'))
    expect(trigger()).toHaveTextContent('严谨')

    fireEvent.click(trigger())
    const solo = screen.getAllByRole('option')[2]
    expect(solo).toBeDisabled()
    expect(solo).toHaveTextContent('不可用')
    expect(solo).toHaveAttribute('title', '不可用：缺少工具：execute_sql、check_sql')
    fireEvent.click(solo)
    expect(useChatModeStore.getState().thinkMode).toBe('rigorous')
  })

  it('一档都不可用：置空并显式写原因，不替用户挑一个默认档', async () => {
    const modes = MODES.map(m => ({ ...m, available: false, reason: '缺少工具：run_semantic_query' }))
    setup(modes)

    await waitFor(() => expect(useChatModeStore.getState().thinkMode).toBe(''))
    expect(trigger()).toHaveTextContent('未指定')
    expect(screen.getByRole('status')).toHaveTextContent('本轮不指定模式')
  })
})
