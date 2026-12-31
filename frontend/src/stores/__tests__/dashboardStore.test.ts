import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { useDashboardStore, isRefreshableDataChart, type Dashboard, type DashboardChart } from '../dashboardStore'
import { toast } from '@/lib/toast'

// Mock the axios client
vi.mock('../../api/client', () => {
  return {
    default: {
      get: vi.fn(),
      post: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
  }
})

import client from '../../api/client'

// Helper to set up mock return values
function mockGet(data: any) {
  vi.mocked(client.get).mockResolvedValue({ data } as any)
}
function mockPost(data: any) {
  vi.mocked(client.post).mockResolvedValue({ data } as any)
}
function mockPut(data?: any) {
  vi.mocked(client.put).mockResolvedValue({ data } as any)
}
function mockDelete() {
  vi.mocked(client.delete).mockResolvedValue({} as any)
}

function makeChart(overrides: Partial<DashboardChart> = {}): DashboardChart {
  return {
    id: 1,
    dashboard_id: 1,
    name: 'Test Chart',
    chart_type: 'bar',
    sql_query: 'SELECT 1',
    config: {},
    position: { x: 0, y: 0, w: 400, h: 300 },
    source_type: 'query',
    source_id: null,
    data_cache: null,
    created_at: '2024-01-01T00:00:00Z',
    updated_at: '2024-01-01T00:00:00Z',
    ...overrides,
  }
}

function makeDashboard(overrides: Partial<Dashboard> = {}): Dashboard {
  return {
    id: 1,
    name: 'Test Dashboard',
    description: '',
    layout: [],
    filters: {},
    params: [],
    page_params: [],
    tags: [],
    status: 'designing',
    owner_id: 1,
    is_public: false,
    is_default: false,
    carousel_interval: 10,
    sort_order: 0,
    charts: [],
    created_at: '2024-01-01T00:00:00Z',
    updated_at: '2024-01-01T00:00:00Z',
    ...overrides,
  }
}

describe('dashboardStore', () => {
  beforeEach(() => {
    useDashboardStore.setState({
      dashboards: [],
      currentId: null,
      loading: false,
      error: null,
      globalFilters: {},
      crossFilters: [],
      favorites: [],
      paramValues: {},
      pageParams: [],
      pageParamValues: {},
      refreshing: false,
      refreshingChartIds: new Set(),
    })
    vi.mocked(client.get).mockReset()
    vi.mocked(client.post).mockReset()
    vi.mocked(client.put).mockReset()
    vi.mocked(client.delete).mockReset()
    window.localStorage.clear()
  })

  describe('loadDashboards', () => {
    it('loads dashboards and sets default', async () => {
      const dashboards = [
        makeDashboard({ id: 1, name: 'A' }),
        makeDashboard({ id: 2, name: 'B', is_default: true }),
      ]
      mockGet(dashboards)

      await useDashboardStore.getState().loadDashboards()
      const state = useDashboardStore.getState()
      expect(state.dashboards).toEqual(dashboards)
      expect(state.currentId).toBe(2)
      expect(state.loading).toBe(false)
    })

    it('sets first dashboard as current when no default', async () => {
      const dashboards = [
        makeDashboard({ id: 1, name: 'A' }),
        makeDashboard({ id: 2, name: 'B' }),
      ]
      mockGet(dashboards)
      useDashboardStore.setState({ currentId: null })

      await useDashboardStore.getState().loadDashboards()
      expect(useDashboardStore.getState().currentId).toBe(1)
    })

    it('preserves existing currentId', async () => {
      const dashboards = [makeDashboard({ id: 1 }), makeDashboard({ id: 2 })]
      mockGet(dashboards)
      useDashboardStore.setState({ currentId: 2 })

      await useDashboardStore.getState().loadDashboards()
      expect(useDashboardStore.getState().currentId).toBe(2)
    })

    it('handles API error gracefully', async () => {
      vi.mocked(client.get).mockRejectedValue(new Error('Network error'))

      await useDashboardStore.getState().loadDashboards()
      expect(useDashboardStore.getState().dashboards).toEqual([])
      expect(useDashboardStore.getState().loading).toBe(false)
    })
  })

  describe('setCurrent', () => {
    it('sets currentId and initializes page params', () => {
      const dashboards = [
        makeDashboard({ id: 1, page_params: [{ name: 'p1', type: 'string', default: 'v1', label: 'P1' }] }),
        makeDashboard({ id: 2 }),
      ]
      useDashboardStore.setState({ dashboards })

      useDashboardStore.getState().setCurrent(1)
      const state = useDashboardStore.getState()
      expect(state.currentId).toBe(1)
      expect(state.pageParams).toEqual([{ name: 'p1', type: 'string', default: 'v1', label: 'P1' }])
      expect(state.pageParamValues).toEqual({ p1: 'v1' })
    })

    it('initializes page param values from defaults', () => {
      const dashboards = [
        makeDashboard({
          id: 1,
          page_params: [
            { name: 'start', type: 'date', default: '2024-01-01', label: 'Start' },
            { name: 'end', type: 'date', default: '2024-12-31', label: 'End' },
          ],
        }),
      ]
      useDashboardStore.setState({ dashboards })

      useDashboardStore.getState().setCurrent(1)
      expect(useDashboardStore.getState().pageParamValues).toEqual({
        start: '2024-01-01',
        end: '2024-12-31',
      })
    })
  })

  describe('toggleFavorite', () => {
    it('adds dashboard to favorites', () => {
      useDashboardStore.setState({ favorites: [] })
      useDashboardStore.getState().toggleFavorite(1)
      expect(useDashboardStore.getState().favorites).toEqual([1])
    })

    it('removes dashboard from favorites', () => {
      useDashboardStore.setState({ favorites: [1, 2, 3] })
      useDashboardStore.getState().toggleFavorite(2)
      expect(useDashboardStore.getState().favorites).toEqual([1, 3])
    })

    it('persists favorites to localStorage', () => {
      useDashboardStore.getState().toggleFavorite(5)
      const saved = JSON.parse(window.localStorage.getItem('dashboard_favorites') || '[]')
      expect(saved).toContain(5)
    })
  })

  describe('setParamValue', () => {
    it('updates a param value', () => {
      useDashboardStore.setState({ paramValues: { site: 'old' } })
      useDashboardStore.getState().setParamValue('site', 'new')
      expect(useDashboardStore.getState().paramValues.site).toBe('new')
    })

    it('adds a new param', () => {
      useDashboardStore.setState({ paramValues: {} })
      useDashboardStore.getState().setParamValue('date', '2024-01-01')
      expect(useDashboardStore.getState().paramValues).toEqual({ date: '2024-01-01' })
    })

    it('preserves other params', () => {
      useDashboardStore.setState({ paramValues: { a: 1, b: 2 } })
      useDashboardStore.getState().setParamValue('b', 99)
      expect(useDashboardStore.getState().paramValues).toEqual({ a: 1, b: 99 })
    })
  })

  describe('setPageParamValue', () => {
    it('updates page param value', () => {
      useDashboardStore.setState({ pageParamValues: { start: '2024-01-01' } })
      useDashboardStore.getState().setPageParamValue('start', '2024-06-01')
      expect(useDashboardStore.getState().pageParamValues.start).toBe('2024-06-01')
    })
  })

  describe('setGlobalFilters', () => {
    it('replaces all global filters', () => {
      useDashboardStore.setState({ globalFilters: { old: 'value' } })
      useDashboardStore.getState().setGlobalFilters({ new: 'filter' })
      expect(useDashboardStore.getState().globalFilters).toEqual({ new: 'filter' })
    })
  })

  describe('CRUD operations', () => {
    it('createDashboard creates and reloads', async () => {
      mockPost({ id: 99 })
      mockGet([makeDashboard({ id: 99, name: 'New' })])

      const id = await useDashboardStore.getState().createDashboard('New')
      expect(id).toBe(99)
      expect(vi.mocked(client.post)).toHaveBeenCalledWith('/dashboard/', { name: 'New', workspace_id: 0 })
    })

    it('deleteDashboard removes and updates currentId', async () => {
      mockDelete()
      mockGet([makeDashboard({ id: 2 })])
      useDashboardStore.setState({
        dashboards: [makeDashboard({ id: 1 }), makeDashboard({ id: 2 })],
        currentId: 1,
      })

      await useDashboardStore.getState().deleteDashboard(1)
      expect(vi.mocked(client.delete)).toHaveBeenCalledWith('/dashboard/1')
    })

    it('updateDashboard calls API and reloads', async () => {
      mockPut()
      mockGet([])

      await useDashboardStore.getState().updateDashboard(1, { name: 'Updated' })
      expect(vi.mocked(client.put)).toHaveBeenCalledWith('/dashboard/1', { name: 'Updated' })
    })
  })

  describe('refreshSingleChart', () => {
    it('refreshes chart into overlay only (never into board cache)', async () => {
      const chart = makeChart({ id: 1, sql_query: 'SELECT 1' })
      const dashboard = makeDashboard({ id: 10, charts: [chart] })
      useDashboardStore.setState({ dashboards: [dashboard], currentId: 10, chartCache: {} })

      mockPost({ columns: ['a', 'b'], rows: [{ a: 1, b: 2 }] })

      await useDashboardStore.getState().refreshSingleChart(1)
      // 第三个参数是 AbortSignal：图表查询可被页面退出中止（新契约，锁定防回归）
      const postArgs = vi.mocked(client.post).mock.calls[0];
      expect(postArgs[0]).toBe('/dashboard/10/charts/1/refresh');
      expect(postArgs[1]).toEqual(expect.objectContaining({ params: {} }));
      expect(postArgs[2]?.signal).toBeInstanceOf(AbortSignal);

      const state = useDashboardStore.getState()
      // 临时查询只进实时覆盖层：不得回写 dashboards[].charts[].data_cache（那是首屏缓存，
      // 回写后会被编辑器保存落库、并把「更新于」/首屏数据污染成临时口径）
      const cache = JSON.parse(state.chartCache[1])
      expect(cache.columns).toEqual(['a', 'b'])
      expect(cache.rows).toEqual([{ a: 1, b: 2 }])
      expect(state.dashboards[0].charts[0].data_cache).toBeNull()
    })

    it('tracks refreshingChartIds', async () => {
      const chart = makeChart({ id: 1 })
      const dashboard = makeDashboard({ id: 10, charts: [chart] })
      useDashboardStore.setState({ dashboards: [dashboard], currentId: 10 })

      let resolvePromise: (v: any) => void
      const pendingPromise = new Promise(r => { resolvePromise = r })
      vi.mocked(client.post).mockReturnValue(pendingPromise as any)

      const refreshPromise = useDashboardStore.getState().refreshSingleChart(1)
      expect(useDashboardStore.getState().refreshingChartIds.has(1)).toBe(true)

      resolvePromise!({ data: { columns: [], rows: [] } })
      await refreshPromise

      expect(useDashboardStore.getState().refreshingChartIds.has(1)).toBe(false)
    })

    it('handles refresh error', async () => {
      const chart = makeChart({ id: 1 })
      const dashboard = makeDashboard({ id: 10, charts: [chart] })
      useDashboardStore.setState({ dashboards: [dashboard], currentId: 10 })

      vi.mocked(client.post).mockRejectedValue(new Error('SQL error'))

      await useDashboardStore.getState().refreshSingleChart(1)
      expect(useDashboardStore.getState().dashboards[0].charts[0].data_cache).toBeNull()
    })
  })

  describe('刷新即真实重查询（缺陷回归锁）', () => {
    it('refreshSingleChart 按显式 dashboardId 发请求，并写入实时取数覆盖层', async () => {
      // 宿主（看板浏览页 / 大屏 / 弹窗页）可以把看板详情放在本地状态：
      // 刷新仍必须打到那张看板，并把结果写进按 chartId 的覆盖层，否则点了没反应
      useDashboardStore.setState({ dashboards: [], currentId: 999, chartCache: {} })
      mockPost({ columns: ['a'], rows: [{ a: 2 }], total: 8 })

      await expect(useDashboardStore.getState().refreshSingleChart(41, { dashboardId: 10, chartName: '月度销量' })).resolves.toBe(true)
      expect(vi.mocked(client.post).mock.calls[0][0]).toBe('/dashboard/10/charts/41/refresh')
      expect(JSON.parse(useDashboardStore.getState().chartCache[41])).toEqual({ columns: ['a'], rows: [{ a: 2 }], total: 8 })
    })

    it('看板上下文缺失时显式报错，不静默 no-op（用户必须知道这次没发起查询）', async () => {
      const errors = vi.spyOn(toast, 'error').mockImplementation(() => '')
      useDashboardStore.setState({ dashboards: [], currentId: null, chartCache: {} })

      await expect(useDashboardStore.getState().refreshSingleChart(41)).resolves.toBe(false)
      expect(client.post).not.toHaveBeenCalled()
      expect(errors).toHaveBeenCalledWith(expect.stringContaining('未发起查询'))
    })

    it('adoptDashboard 把宿主看板登记为当前上下文，并复位其参数默认值', () => {
      useDashboardStore.setState({ dashboards: [], currentId: null, paramValues: { stale: 'x' }, pageParamValues: { stale: 'y' } })
      const dashboard = makeDashboard({
        id: 12,
        params: [{ name: 'd', label: '日期', type: 'date', default: '2026-10-01' }],
        page_params: [{ name: 'p', type: 'string', default: 'x', label: 'P' }],
        charts: [makeChart({ id: 3, dashboard_id: 12 })],
      })

      useDashboardStore.getState().adoptDashboard(dashboard)
      const state = useDashboardStore.getState()
      expect(state.currentId).toBe(12)
      expect(state.dashboards.map(d => d.id)).toEqual([12])
      expect(state.paramValues).toEqual({ d: '2026-10-01' })
      expect(state.pageParamValues).toEqual({ p: 'x' })
    })

    it('adoptDashboard 丢弃该板的临时查询覆盖层（落库数据不得被旧临时结果盖住）', () => {
      const board = makeDashboard({
        id: 20,
        charts: [makeChart({ id: 7, dashboard_id: 20 }), makeChart({ id: 8, dashboard_id: 20 })],
      })
      const otherBoardCache = '{"columns":["x"],"rows":[]}'
      useDashboardStore.setState({
        dashboards: [board],
        currentId: 20,
        // 7/8 = 本板两图的临时查询结果，99 = 别的板（撤层只作废本板）
        chartCache: { 7: '{"columns":["t"],"rows":[[1]]}', 8: '{"columns":["t"],"rows":[[2]]}', 99: otherBoardCache },
      })

      useDashboardStore.getState().adoptDashboard(board)

      // 整板刷新/重新打开看板都会重新登记载荷：旧覆盖层必须清掉，
      // 否则点「刷新」看到的仍是上一次临时查询（看起来刷新没生效）
      expect(useDashboardStore.getState().chartCache).toEqual({ 99: otherBoardCache })
    })

    it('整板刷新进度：按图落覆盖层并记"已完成"，新一轮刷新清空进度', () => {
      const board = makeDashboard({
        id: 20,
        charts: [makeChart({ id: 7, dashboard_id: 20 }), makeChart({ id: 8, dashboard_id: 20 })],
      })
      useDashboardStore.setState({
        dashboards: [board], currentId: 20, chartCache: {},
        refreshingBoardIds: new Set(), boardRefreshedIds: new Set(),
      })
      useDashboardStore.getState().setBoardRefreshing(20, true)
      expect(useDashboardStore.getState().boardRefreshedIds.size).toBe(0)

      useDashboardStore.getState().applyBoardRefreshCharts(20, [
        { id: 7, data_cache: '{"columns":["a"],"rows":[[1]]}' },
        // 别的板的图：进度/覆盖层都只能收本板（防串板）
        { id: 9, data_cache: '{"columns":["b"],"rows":[[2]]}' },
      ])
      const state = useDashboardStore.getState()
      expect(JSON.parse(state.chartCache[7]).rows).toEqual([[1]])
      expect(state.chartCache[9]).toBeUndefined()
      expect([...state.boardRefreshedIds]).toEqual([7])

      // 重新发起整板刷新：进度从零开始，上一轮的"已完成"不得继续免蒙层
      useDashboardStore.getState().setBoardRefreshing(20, false)
      useDashboardStore.getState().setBoardRefreshing(20, true)
      expect(useDashboardStore.getState().boardRefreshedIds.size).toBe(0)
    })

    it('整板刷新把参数诊断随覆盖层一起落到图卡（缺参不再静默按默认值出数）', () => {
      // 整板刷新在 worker 里跑、浏览器拿不到当次响应：诊断只能随 data_cache 落库后读回
      const board = makeDashboard({
        id: 20,
        charts: [makeChart({ id: 7, dashboard_id: 20 })],
      })
      useDashboardStore.setState({
        dashboards: [board], currentId: 20, chartCache: {}, paramDiagnostics: {},
        refreshingBoardIds: new Set([20]), boardRefreshedIds: new Set(),
      })
      useDashboardStore.getState().applyBoardRefreshCharts(20, [
        { id: 7, data_cache: JSON.stringify({
          columns: ['a'], rows: [[0]],
          unbound_params: [{ key: 'app_code', label: '应用编码' }],
          param_notes: ['本次按数据集默认口径出数'],
        }) },
      ])
      const diag = useDashboardStore.getState().paramDiagnostics[7]
      expect(diag.unbound).toEqual([{ key: 'app_code', label: '应用编码' }])
      expect(diag.notes).toEqual(['本次按数据集默认口径出数'])
    })

    it('adoptDashboard 按落库载荷重建诊断，并清掉上一轮临时查询留下的角标', () => {
      const board = makeDashboard({
        id: 20,
        charts: [makeChart({
          id: 7, dashboard_id: 20,
          data_cache: JSON.stringify({
            columns: ['a'], rows: [[1]],
            unbound_params: [{ key: 'app_code', label: '应用编码' }],
          }),
        })],
      })
      useDashboardStore.setState({
        dashboards: [board], currentId: 20,
        paramDiagnostics: { 7: { unbound: [], notes: [], notice: '在排队，请稍后重试' } },
      })
      useDashboardStore.getState().adoptDashboard(board as any)
      const diag = useDashboardStore.getState().paramDiagnostics[7]
      expect(diag.unbound).toEqual([{ key: 'app_code', label: '应用编码' }])
      expect(diag.notice).toBeUndefined()
    })

    it('refreshCharts 覆盖数据集图与 AS-BOT 设计图，排除控件与未绑源样式示例图', async () => {
      mockPost({ columns: ['a'], rows: [] })
      const charts = [
        makeChart({ id: 1, sql_query: 'SELECT 1' }),
        makeChart({ id: 2, sql_query: '', source_type: 'dataset', source_id: 9 }),
        makeChart({ id: 3, sql_query: '', config: { as_bot_design: true } }),
        makeChart({ id: 4, chart_type: 'widget_search', sql_query: '' }),
        makeChart({ id: 5, sql_query: 'SELECT demo', config: { demoData: true } }),
      ]

      await expect(useDashboardStore.getState().refreshCharts(10, charts as any)).resolves.toBe(true)
      expect(vi.mocked(client.post).mock.calls.map(([url]) => url).sort()).toEqual([
        '/dashboard/10/charts/1/refresh',
        '/dashboard/10/charts/2/refresh',
        '/dashboard/10/charts/3/refresh',
      ])
    })

    it('刷新请求带上当前看板参数（日期区间等不得丢）', async () => {
      mockPost({ columns: ['a'], rows: [] })
      useDashboardStore.setState({ paramValues: { start: '2026-10-01' }, pageParamValues: { region: '华东' } })

      await useDashboardStore.getState().refreshSingleChart(7, { dashboardId: 10 })
      expect(vi.mocked(client.post).mock.calls[0][1]).toEqual(expect.objectContaining({
        params: { start: '2026-10-01', region: '华东' },
      }))
    })

    it('切换看板中止上一块板在跑的查询，不谎报失败也不占查询池', async () => {
      useDashboardStore.setState({
        dashboards: [makeDashboard({ id: 10, charts: [makeChart({ id: 7, dashboard_id: 10 })] }), makeDashboard({ id: 11 })],
        currentId: 10, chartCache: {},
      })
      vi.mocked(client.post).mockReturnValue(new Promise(() => {}) as any)
      const inflight = useDashboardStore.getState().refreshSingleChart(7)
      expect(useDashboardStore.getState().refreshingChartIds.has(7)).toBe(true)

      useDashboardStore.getState().setCurrent(11)
      await expect(inflight).resolves.toBe(false)
      const state = useDashboardStore.getState()
      expect(state.refreshingChartIds.size).toBe(0)
      expect(state.refreshing).toBe(false)
    })

    it('isRefreshableDataChart 与刷新口径一致', () => {
      expect(isRefreshableDataChart(makeChart({ id: 1 }))).toBe(true)
      expect(isRefreshableDataChart(makeChart({ id: 2, sql_query: '', semantic_query: { object: 'orders' } }))).toBe(true)
      expect(isRefreshableDataChart(makeChart({ id: 3, sql_query: '', source_type: 'dataset', source_id: 4 }))).toBe(true)
      expect(isRefreshableDataChart(makeChart({ id: 4, chart_type: 'widget_button', sql_query: 'SELECT 1' }))).toBe(false)
      expect(isRefreshableDataChart(makeChart({ id: 5, sql_query: 'SELECT 1', config: { demoData: true } }))).toBe(false)
      expect(isRefreshableDataChart(makeChart({ id: 6, sql_query: '', source_type: 'query' }))).toBe(false)
    })
  })

  describe('setPageParams', () => {
    it('sets page params and initializes values', () => {
      useDashboardStore.setState({ pageParamValues: {} })
      useDashboardStore.getState().setPageParams([
        { name: 'a', type: 'string', default: '1', label: 'A' },
        { name: 'b', type: 'number', default: '2', label: 'B' },
      ])
      const state = useDashboardStore.getState()
      expect(state.pageParams).toHaveLength(2)
      expect(state.pageParamValues).toEqual({ a: '1', b: '2' })
    })

    it('preserves existing values', () => {
      useDashboardStore.setState({ pageParamValues: { a: 'existing' } })
      useDashboardStore.getState().setPageParams([
        { name: 'a', type: 'string', default: 'default', label: 'A' },
        { name: 'b', type: 'string', default: 'new', label: 'B' },
      ])
      expect(useDashboardStore.getState().pageParamValues).toEqual({ a: 'existing', b: 'new' })
    })
  })

  describe('saveLayout', () => {
    it('updates chart positions in store', async () => {
      const charts = [
        makeChart({ id: 1, position: { x: 0, y: 0, w: 400, h: 300 } }),
        makeChart({ id: 2, position: { x: 0, y: 0, w: 400, h: 300 } }),
      ]
      const dashboard = makeDashboard({ id: 10, charts })
      useDashboardStore.setState({ dashboards: [dashboard] })

      mockPut()

      await useDashboardStore.getState().saveLayout(10, [
        { chart_id: 1, position: { x: 100, y: 200, w: 500, h: 400 } },
        { chart_id: 2, position: { x: 0, y: 600, w: 300, h: 200 } },
      ])

      const updatedCharts = useDashboardStore.getState().dashboards[0].charts
      expect(updatedCharts[0].position).toEqual({ x: 100, y: 200, w: 500, h: 400 })
      expect(updatedCharts[1].position).toEqual({ x: 0, y: 600, w: 300, h: 200 })
    })
  })

  describe('保存契约与看板隔离', () => {
    it('addChart 返回真实 ID、本地合并且 deferReload 不重载', async () => {
      mockPost({ id: 42 })
      useDashboardStore.setState({ dashboards: [makeDashboard({ id: 10, charts: [] })], currentWorkspaceId: 10 })
      const getSpy = vi.mocked(client.get)
      const newId = await useDashboardStore.getState().addChart(10, makeChart({ id: -1 }) as any, true)
      expect(newId).toBe(42)
      expect(useDashboardStore.getState().dashboards[0].charts[0].id).toBe(42)
      expect(getSpy).not.toHaveBeenCalled()
    })

    it('addChart 无有效 ID 时抛错不静默', async () => {
      mockPost({})
      useDashboardStore.setState({ dashboards: [makeDashboard({ id: 10, charts: [] })] })
      await expect(useDashboardStore.getState().addChart(10, makeChart({ id: -1 }) as any, true)).rejects.toThrow()
    })

    it('updateChart 只提交变更字段并保留语义/查询', async () => {
      mockPut()
      const chart = makeChart({ id: 5, semantic_query: { object: 'x' }, query_source: 'semantic', sql_query: '' })
      useDashboardStore.setState({ dashboards: [makeDashboard({ id: 10, charts: [chart] })] })
      await useDashboardStore.getState().updateChart(10, 5, { config: { vis: { version: 1 } } } as any, true)
      expect(vi.mocked(client.put)).toHaveBeenCalledWith('/dashboard/10/charts/5', { config: { vis: { version: 1 } } })
      const kept = useDashboardStore.getState().dashboards[0].charts[0]
      expect(kept.semantic_query).toEqual({ object: 'x' })
      expect(kept.query_source).toBe('semantic')
    })

    it('updateDashboard 将 page_params 落进 filters 不新增字段', async () => {
      mockPut()
      useDashboardStore.setState({ dashboards: [makeDashboard({ id: 10, filters: { keep: 1 } })] })
      await useDashboardStore.getState().updateDashboard(10, { page_params: [{ name: 'a', type: 'string', default: '', label: 'A' }] } as any, true)
      const body = vi.mocked(client.put).mock.calls[0][1] as any
      expect(body.page_params).toBeUndefined()
      expect(body.filters.pageParams).toHaveLength(1)
      expect(body.filters.keep).toBe(1)
    })

    it('loadDashboards 失败保留本地数据并置错误', async () => {
      useDashboardStore.setState({ dashboards: [makeDashboard({ id: 10 })], currentWorkspaceId: 10 })
      vi.mocked(client.get).mockRejectedValue(new Error('down'))
      await useDashboardStore.getState().loadDashboards(10)
      expect(useDashboardStore.getState().dashboards).toHaveLength(1)
      expect(useDashboardStore.getState().error).toMatch(/加载失败/)
    })

    it('切换看板重置参数状态且乱序刷新不回写', async () => {
      const dash = makeDashboard({ id: 10, params: [{ name: 'p', type: 'text', label: 'P', default: 'd' }],
        charts: [makeChart({ id: 5 })] })
      useDashboardStore.setState({ dashboards: [dash], currentId: 999, paramValues: { p: 'edited' }, globalFilters: { x: 1 } })
      useDashboardStore.getState().setCurrent(10)
      // 切到不同看板重置临时过滤并从默认重建参数
      expect(useDashboardStore.getState().globalFilters).toEqual({})
      expect(useDashboardStore.getState().paramValues).toEqual({ p: 'd' })

      // 乱序响应：先发慢后回，晚到的旧请求不得覆盖新结果
      let resolveFirst: (v: any) => void = () => {}
      vi.mocked(client.post).mockImplementationOnce(() => new Promise(r => { resolveFirst = r; }))
        .mockResolvedValueOnce({ data: { columns: ['x'], rows: [[2]] } } as any)
      const p1 = useDashboardStore.getState().refreshSingleChart(5)
      await useDashboardStore.getState().refreshSingleChart(5)
      resolveFirst({ data: { columns: ['x'], rows: [[1]] } })
      await p1
      // 晚到的旧响应不得覆盖新结果（覆盖层是唯一写处，看板缓存不动）
      expect(JSON.parse(useDashboardStore.getState().chartCache[5]).rows).toEqual([[2]])
      expect(useDashboardStore.getState().dashboards[0].charts[0].data_cache).toBeNull()
    })
  })

  describe('createFromTemplate（导入即见效果）', () => {
    /** 看板创建/更新/图表新增/回盘加载一条通道走 mock，按 URL 分发 */
    const install = (charts: any[]) => {
      const posts: Array<[string, any]> = []
      let nextId = 100
      vi.mocked(client.post).mockImplementation(async (url: string, body: any) => {
        posts.push([url, body])
        if (url === '/dashboard/') return { data: { id: 7 } } as any
        if (url.endsWith('/charts')) return { data: { id: nextId++ } } as any
        return { data: {} } as any
      })
      vi.mocked(client.put).mockResolvedValue({ data: {} } as any)
      vi.mocked(client.get).mockResolvedValue({ data: [makeDashboard({ id: 7, charts })] } as any)
      return posts
    }

    it('样式模板图卡只落内置示例数据，不携带任何 SQL', async () => {
      const posts = install([])
      await useDashboardStore.getState().createFromTemplate({
        name: '销售概览',
        charts: [{
          name: '销售趋势', chart_type: 'line', position: { x: 20, y: 20, w: 600, h: 320 },
          config: { xCol: 'dt', yCol: 'sales' },
          sample: { columns: ['dt', 'sales'], rows: [{ dt: '10-19', sales: 182 }] },
        }],
      })
      const chartPost = posts.find(([url]) => url.endsWith('/charts'))!
      const payload = chartPost[1]
      expect(payload.data_cache).toEqual({ columns: ['dt', 'sales'], rows: [{ dt: '10-19', sales: 182 }] })
      expect(payload.config.demoData).toBe(true)
      // 样式模板不假设环境里的表结构：不携带口径字段、无 demoSql、不进取数队列
      expect(payload.sql_query).toBeUndefined()
      expect(payload.config.demoSql).toBeUndefined()
      expect(payload.source_type).toBe('template')
      expect(JSON.stringify(payload)).not.toMatch(/SELECT/)
    })

    it('导入体的字符串形态示例数据同样按样式图处理；存量图降为占位图（不携口径/不注入缓存）', async () => {
      const posts = install([])
      await useDashboardStore.getState().createFromTemplate({
        name: '导入的看板',
        charts: [
          { name: '样式图', chart_type: 'bar', position: {}, config: { xCol: 'a', yCol: 'b' },
            sample: JSON.stringify({ columns: ['a', 'b'], rows: [{ a: 'x', b: 1 }] }) },
          { name: '真实图', chart_type: 'bar', position: {}, config: { sql: 'SELECT stale', datasource_id: 5 },
            sql_query: 'SELECT 1', data_cache: JSON.stringify({ columns: ['x'], rows: [[1]] }) },
        ],
      })
      const payloads = posts.filter(([url]) => url.endsWith('/charts')).map(([, b]) => b)
      expect(payloads[0].data_cache).toEqual({ columns: ['a', 'b'], rows: [{ a: 'x', b: 1 }] })
      expect(payloads[0].config.demoData).toBe(true)
      expect(payloads[0].sql_query).toBeUndefined()
      // 存量图的 data_cache 是真实取数结果，客户端不得重放注入（服务端也会 400 拒）
      expect(payloads[1].config.demoData).toBeUndefined()
      expect(payloads[1].data_cache).toBeUndefined()
      expect(payloads[1].config.sql).toBeUndefined()
      // 旧直连通道残留键不回填：图表通道只由 source_type/source_id 表达
      expect(payloads[1].config.datasource_id).toBeUndefined()
      // 带手填 SQL 的存量图 → 降为占位图（服务端写入口会拒任何 sql_query）
      expect(payloads[1].sql_query).toBeUndefined()
      expect(payloads[1].source_type).toBe('empty')
      expect(payloads[1].source_id).toBeNull()
    })
  })
})

describe('resetParams（看板参数重置的唯一口径）', () => {
  const dash = (over: any = {}): Dashboard => ({
    id: 77, name: '异常上报', charts: [], params: [], page_params: [], filters: {}, ...over,
  } as any);

  it('两个命名空间一起恢复声明默认值，并触发重查', async () => {
    useDashboardStore.setState({
      currentId: 77,
      dashboards: [dash({
        params: [{ name: 'legacy_date', type: 'date', label: '遗留日期', default: '2026-01-01' }],
        page_params: [{ name: 'start_time', type: 'string', label: '开始日期', default: '' }],
      })] as any,
      paramValues: { legacy_date: '2026-11-01', date_range: { start: 'a', end: 'b' } },
      pageParamValues: { start_time: '2026-11-01' },
    } as any);
    const refresh = vi.spyOn(useDashboardStore.getState(), 'refreshCharts').mockResolvedValue(true);
    await useDashboardStore.getState().resetParams(77);
    const s = useDashboardStore.getState();
    expect(s.paramValues.legacy_date).toBe('2026-01-01');   // 声明默认值，不是空串
    expect(s.pageParamValues.start_time).toBe('');
    expect(s.paramValues.date_range).toBe('');              // 控件写的区间值一并清掉
    expect(refresh).toHaveBeenCalledWith(77);               // 重置要立刻反映到数据
  });

  it('控件 bind_param 驱动的键即使没登记在参数定义里也会被清', async () => {
    useDashboardStore.setState({
      currentId: 1,
      dashboards: [{ id: 1, name: 'x', charts: [{ chart_type: 'widget_daterange',
        config: { paramKey: 'window', bind_param: 'from_date,to_date' } }], params: [], page_params: [], filters: {} }] as any,
      paramValues: { window: { start: 'a', end: 'b' } },
      pageParamValues: { from_date: 'a', to_date: 'b' },
    } as any);
    vi.spyOn(useDashboardStore.getState(), 'refreshCharts').mockResolvedValue(true);
    await useDashboardStore.getState().resetParams(1);
    const s = useDashboardStore.getState();
    expect(s.paramValues.window).toBe('');
    expect(s.pageParamValues.from_date).toBe('');
    expect(s.pageParamValues.to_date).toBe('');
  });

  it('看板不在 store 上下文里时显式报错，不假装重置成功', async () => {
    useDashboardStore.setState({ currentId: null, dashboards: [] as any } as any);
    const refresh = vi.spyOn(useDashboardStore.getState(), 'refreshCharts').mockResolvedValue(true);
    refresh.mockClear();          // 同一个属性上的 spy 会复用实例，前面用例的调用记录得洗掉
    const error = vi.spyOn(toast, 'error').mockImplementation(() => '' as any);
    error.mockClear();
    expect(await useDashboardStore.getState().resetParams(999)).toBe(false);
    expect(error).toHaveBeenCalled();
    expect(refresh).not.toHaveBeenCalled();
  });
});

describe('看板清单服务端真分页（store 侧）', () => {
  const envelope = (ids: number[], total: number) => ({
    items: ids.map((id) => makeDashboard({ id, name: `D${id}` })),
    total,
    page: 2,
    page_size: 20,
  });

  beforeEach(() => {
    useDashboardStore.setState({
      dashboards: [], currentId: null, loading: false, error: null, favorites: [],
      listMode: 'full', listTotal: 0, listPage: 1, listPageSize: 20, listFilters: {},
      currentWorkspaceId: 0,
    } as any);
    vi.mocked(client.get).mockReset();
    vi.mocked(client.post).mockReset();
    window.localStorage.clear();
  });

  it('分页请求带 page/page_size 与筛选，总数渲染自服务端 total 而非页长', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: envelope([3, 4], 46) } as any);

    await useDashboardStore.getState().loadDashboardPage({
      workspaceId: 3, page: 2, pageSize: 20,
      filters: { search: ' 订单 ', status: 'enabled', tags: ['销售', '库存'], favoritesOnly: false },
    });

    const url = vi.mocked(client.get).mock.calls[0][0] as string;
    expect(url).toContain('page=2');
    expect(url).toContain('page_size=20');
    expect(url).toContain('workspace_id=3');
    expect(url).toContain('search=%E8%AE%A2%E5%8D%95');   // 关键词下推 SQL，不是前端 filter
    expect(url).toContain('status=enabled');
    expect(url).toContain('tags=%E9%94%80%E5%94%AE%2C%E5%BA%93%E5%AD%98');
    expect(url).not.toContain('favorite_ids');
    const s = useDashboardStore.getState();
    expect(s.listMode).toBe('page');
    expect(s.dashboards.map((d) => d.id)).toEqual([3, 4]);
    expect(s.listTotal).toBe(46);                          // 共 46 条，不是本页 2 条
    expect(s.loading).toBe(false);
  });

  it('翻页与改档位都重新请求，不在前端对全量切片', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: envelope([1, 2], 46) } as any);
    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, page: 1, pageSize: 50 });
    await useDashboardStore.getState().loadDashboardPage({ page: 3 });
    const calls = vi.mocked(client.get).mock.calls.map((c) => c[0] as string);
    expect(calls[0]).toContain('page=1');
    expect(calls[0]).toContain('page_size=50');
    expect(calls[1]).toContain('page=3');
    expect(calls[1]).toContain('page_size=50');            // 档位沿用上次值，不静默回 20
  });

  it('末页删空 → 收敛到最后一个有效页重取，不停在空白页', async () => {
    vi.mocked(client.get)
      .mockResolvedValueOnce({ data: { items: [], total: 40, page: 3, page_size: 20 } } as any)
      .mockResolvedValueOnce({ data: { items: [makeDashboard({ id: 41 })], total: 40, page: 2, page_size: 20 } } as any);

    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, page: 3, pageSize: 20 });

    expect(client.get).toHaveBeenCalledTimes(2);
    expect(vi.mocked(client.get).mock.calls[1][0]).toContain('page=2');
    const s = useDashboardStore.getState();
    expect(s.listPage).toBe(2);
    expect(s.dashboards).toHaveLength(1);
  });

  it('分页模式不自动把「当前看板」拽成本页第一块', async () => {
    useDashboardStore.setState({ currentId: 99 } as any);
    vi.mocked(client.get).mockResolvedValue({ data: envelope([3, 4], 46) } as any);
    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, page: 2 });
    expect(useDashboardStore.getState().currentId).toBe(99);
  });

  it('仅收藏且本地无收藏 → 不发请求直接空清单（不是静默降级）', async () => {
    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, filters: { favoritesOnly: true } });
    expect(client.get).not.toHaveBeenCalled();
    const s = useDashboardStore.getState();
    expect(s.dashboards).toEqual([]);
    expect(s.listTotal).toBe(0);
  });

  it('仅收藏把本地收藏 id 作为过滤条件下发（交集由服务端与可见集算）', async () => {
    useDashboardStore.setState({ favorites: [5, 6] } as any);
    vi.mocked(client.get).mockResolvedValue({ data: envelope([5], 1) } as any);
    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, filters: { favoritesOnly: true } });
    expect(vi.mocked(client.get).mock.calls[0][0]).toContain('favorite_ids=5%2C6');
  });

  it('reloadList 按 listMode 分派：分页态只重取当前页，全量态仍拿裸数组', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: envelope([3], 46) } as any);
    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, page: 2 });
    vi.mocked(client.get).mockClear();

    await useDashboardStore.getState().reloadList(3);
    expect(vi.mocked(client.get).mock.calls[0][0]).toContain('page_size=');

    useDashboardStore.setState({ listMode: 'full' } as any);
    vi.mocked(client.get).mockClear();
    await useDashboardStore.getState().reloadList(3);
    expect(vi.mocked(client.get).mock.calls[0][0]).not.toContain('page_size=');
  });

  it('信封形状不对（拿到裸数组）→ 显式报错并保留旧清单，不静默当空页', async () => {
    useDashboardStore.setState({ currentWorkspaceId: 3, dashboards: [makeDashboard({ id: 1 })] } as any);
    vi.mocked(client.get).mockResolvedValue({ data: [makeDashboard({ id: 2 })] } as any);
    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3 });
    const s = useDashboardStore.getState();
    expect(s.error).toBeTruthy();
    expect(s.dashboards.map((d) => d.id)).toEqual([1]);
  });

  it('过期响应丢弃：慢的第 1 页不得覆盖快的第 2 页', async () => {
    useDashboardStore.setState({ listMode: 'page', listPage: 2, currentWorkspaceId: 3 } as any);
    let resolveSlow: (v: any) => void = () => {};
    vi.mocked(client.get)
      .mockImplementationOnce(() => new Promise((r) => { resolveSlow = r; }) as any)
      .mockResolvedValueOnce({ data: envelope([7, 8], 46) } as any);

    const slow = useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, page: 1 });
    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, page: 2 });
    resolveSlow({ data: envelope([1, 2], 46) });
    await slow;

    const s = useDashboardStore.getState();
    expect(s.dashboards.map((d) => d.id)).toEqual([7, 8]);
    expect(s.listPage).toBe(2);
  });

  it('moveDashboard 打 /dashboard/move，成功重取当前页、被拒原样回传服务端原因', async () => {
    vi.mocked(client.post).mockResolvedValue({ data: { moved: true } } as any);
    const reload = vi.spyOn(useDashboardStore.getState(), 'reloadList').mockResolvedValue(undefined);
    const out = await useDashboardStore.getState().moveDashboard(4, 1);
    expect(out.moved).toBe(true);
    expect(vi.mocked(client.post).mock.calls[0]).toEqual(['/dashboard/move', { dashboard_id: 4, direction: 1 }]);
    expect(reload).toHaveBeenCalled();

    vi.mocked(client.post).mockRejectedValue({ response: { data: { detail: '已在置顶区边界，无法继续上移' } } } as any);
    const refused = await useDashboardStore.getState().moveDashboard(4, -1);
    expect(refused).toEqual({ moved: false, message: '已在置顶区边界，无法继续上移' });
  });

  it('reset 把分页档位一并恢复默认（档位跨会话残留会把 totalPages 算成 1，翻页按钮看着失效）', async () => {
    vi.mocked(client.get).mockResolvedValue({ data: envelope([1], 46) } as any);
    await useDashboardStore.getState().loadDashboardPage({ workspaceId: 3, page: 1, pageSize: 100 });
    expect(useDashboardStore.getState().listPageSize).toBe(100);
    useDashboardStore.getState().reset();
    const s = useDashboardStore.getState();
    expect(s.listPageSize).toBe(20);
    expect(s.listMode).toBe('full');
    expect(s.listPage).toBe(1);
    expect(s.listFilters).toEqual({});
  });

  it('标签候选走独立接口（分页后不能从当前页求并集）', async () => {    vi.mocked(client.get).mockResolvedValue({ data: ['订单', '库存'] } as any);
    const tags = await useDashboardStore.getState().loadDashboardTags(3);
    expect(vi.mocked(client.get).mock.calls[0][0]).toBe('/dashboard/tags?workspace_id=3');
    expect(tags).toEqual(['订单', '库存']);
  });

  describe('嵌入页预池在飞合并（仅嵌入生效、不缓存结果、错误各自落卡）', () => {
    const dsChart = (id: number, extra: Partial<DashboardChart> = {}) => makeChart({
      id, dashboard_id: 10, chart_type: 'big_number_trend', sql_query: '',
      source_type: 'dataset', source_id: 311, config: { pageSize: 20 }, ...extra,
    });

    beforeEach(() => {
      window.history.replaceState({}, '', '/embed/view/10');
      useDashboardStore.getState().cancelChartRefresh();
      vi.mocked(client.post).mockReset();
    });

    afterEach(() => {
      window.history.replaceState({}, '', '/');
      useDashboardStore.getState().cancelChartRefresh();
      vi.restoreAllMocks();
    });

    it('4 张同数据集同口径 KPI（展示 yCol 不同）只发 1 次请求，4 张卡各自落数据并清骨架', async () => {
      const charts = [
        dsChart(1, { config: { pageSize: 20, yCol: '在线设备数' } }),
        dsChart(2, { config: { pageSize: 20, yCol: '离线设备数' } }),
        dsChart(3, { config: { pageSize: 20, yCol: '告警数' } }),
        dsChart(4, { config: { pageSize: 20, yCol: '过保数' } }),
      ];
      useDashboardStore.setState({
        dashboards: [makeDashboard({ id: 10, charts })], currentId: 10, chartCache: {}, refreshingChartIds: new Set(),
      });
      let release!: (v: any) => void;
      vi.mocked(client.post).mockReturnValue(new Promise(r => { release = r; }) as any);

      const ps = charts.map(c => useDashboardStore.getState().refreshSingleChart(c.id, { dashboardId: 10 }));
      expect(vi.mocked(client.post)).toHaveBeenCalledTimes(1);
      expect([...useDashboardStore.getState().refreshingChartIds].sort()).toEqual([1, 2, 3, 4]);

      release({ data: { columns: ['在线设备数', '离线设备数'], rows: [[9, 1]] } });
      expect(await Promise.all(ps)).toEqual([true, true, true, true]);
      for (const id of [1, 2, 3, 4]) {
        expect(JSON.parse(useDashboardStore.getState().chartCache[id]!).rows).toEqual([[9, 1]]);
      }
      expect(useDashboardStore.getState().refreshingChartIds.size).toBe(0);

      // 在飞结束后再次刷新必须重新发请求（合并不做结果缓存）
      mockPost({ columns: ['v'], rows: [[10]] });
      await expect(useDashboardStore.getState().refreshSingleChart(1, { dashboardId: 10 })).resolves.toBe(true);
      expect(vi.mocked(client.post)).toHaveBeenCalledTimes(2);
    });

    it('负向：不同 limit / 不同数据集不合并；非嵌入页面同口径也不合并（原生写服务端缓存不受影响）', async () => {
      mockPost({ columns: ['v'], rows: [[1]] });
      const diff = [
        dsChart(1, { config: { limit: 100 } }),
        dsChart(2, { config: { limit: 200 } }),
        dsChart(3, { source_id: 312 }),
      ];
      useDashboardStore.setState({ dashboards: [makeDashboard({ id: 10, charts: diff })], currentId: 10 });
      await Promise.all(diff.map(c => useDashboardStore.getState().refreshSingleChart(c.id, { dashboardId: 10 })));
      expect(vi.mocked(client.post)).toHaveBeenCalledTimes(3);

      vi.mocked(client.post).mockClear();
      window.history.replaceState({}, '', '/dashboard/10');
      const same = [dsChart(1), dsChart(2)];
      useDashboardStore.setState({ dashboards: [makeDashboard({ id: 10, charts: same })], currentId: 10 });
      await Promise.all(same.map(c => useDashboardStore.getState().refreshSingleChart(c.id, { dashboardId: 10 })));
      expect(vi.mocked(client.post)).toHaveBeenCalledTimes(2);
    });

    it('合并请求失败：4 张卡都返回 false 且各自留下服务端可读错因，不写假数据', async () => {
      vi.spyOn(toast, 'error').mockImplementation(() => '');
      const charts = [dsChart(1), dsChart(2), dsChart(3), dsChart(4)];
      useDashboardStore.setState({
        dashboards: [makeDashboard({ id: 10, charts })], currentId: 10,
        chartCache: {}, paramDiagnostics: {}, refreshingChartIds: new Set(),
      });
      vi.mocked(client.post).mockRejectedValue({ response: { data: { detail: '数据源并发已满，请稍后重试' } } });

      const results = await Promise.all(charts.map(c => useDashboardStore.getState().refreshSingleChart(c.id, { dashboardId: 10 })));
      expect(results).toEqual([false, false, false, false]);
      expect(vi.mocked(client.post)).toHaveBeenCalledTimes(1);
      for (const id of [1, 2, 3, 4]) {
        expect(useDashboardStore.getState().paramDiagnostics[id]?.notice).toContain('数据源并发已满');
        expect(useDashboardStore.getState().chartCache[id]).toBeUndefined();
      }
      expect(useDashboardStore.getState().refreshingChartIds.size).toBe(0);
    });
  });
});
