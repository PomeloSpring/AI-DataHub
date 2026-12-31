import { create } from 'zustand';
import { toast } from '@/lib/toast';
import client from '../api/client';
import { invalidateCatalogCache } from '@/lib/dashboardCatalog';
import { chartQueryPool } from '@/lib/chartQueryPool';
import { templateChartPayload, isDemoChart } from '@/lib/dashboardDemo';
import { pageSizeOf } from '@/lib/dashboardDesign';
import { boundParamKeys } from '@/lib/dashboardParamAssembly';
import { parseI18nBlob } from '@/lib/i18nValue';

export interface DashboardChart {
  id: number;
  dashboard_id: number;
  name: string;
  /** 双语：{field: {locale: text}}，i18n 覆盖层（含 config['en-US'].title/description/content/label 等） */
  i18n?: Record<string, any> | string;
  /** 非默认语言下后端本地化时备份的中文事实源 */
  name_zh?: string;
  config_zh?: Record<string, any>;
  /** B1 展示层映射（仅非默认语言下发）：列名/枚举值 → 英文标签；SQL/筛选/下钻仍用原值 */
  label_map?: { columns?: Record<string, string>; values?: Record<string, string> } | string;
  i18n_fallback_fields?: string[];
  label_map_error?: string;
  chart_type: string;
  /** 旧版残留（服务端可能仍读出）：图表不再携带口径，写入口已拒收 SQL，渲染不再依赖它 */
  sql_query?: string | null;
  /** 嵌入详情剥除 sql_query 后由服务端显式标记可刷新（widget_* 与演示图仍在前置分支排除） */
  can_refresh?: boolean;
  semantic_query?: Record<string, any> | null;
  query_source?: 'raw_sql' | 'semantic';
  config: Record<string, any>;
  position: { x: number; y: number; w: number; h: number };
  source_type: string;
  source_id: number | null;
  data_cache: string | null;
  created_at: string;
  updated_at: string;
}

export interface DashboardParam {
  name: string;
  label: string;
  /** `text` 是历史别名（等价 `string`）；两套命名空间的类型词汇 2026-11-10 收敛为一份 */
  type: 'select' | 'string' | 'text' | 'number' | 'date' | 'date_range';
  options?: string[];
  default?: string;
  placeholder?: string;
}

export interface PageParam {
  name: string;
  type: 'string' | 'number' | 'date' | 'date_range' | 'select';
  default: string;
  label: string;
  options?: string[];
  /**
   * 看板级常数：值仍随取数下发，但页面上只呈现不可改。
   * 单 App 看板的分析对象（app_code）靠它固定：给个能改的输入口，
   * 用户改掉后标题写着 A 的看板就在算 B —— 错数比没答案更糟。
   */
  readonly?: boolean;
}

export type DashboardStatus = 'designing' | 'enabled' | 'closed';

export interface Dashboard {
  id: number;
  name: string;
  description: string;
  layout: any[];
  filters: Record<string, any>;
  params: DashboardParam[];
  page_params: PageParam[];
  /** 看板自由标签（后端归一为字符串数组；仅管理页过滤用，不参与取数/权限） */
  tags?: string[];
  status: DashboardStatus;
  owner_id: number;
  is_public: boolean;
  is_default: boolean;
  carousel_interval: number;
  sort_order: number;
  charts: DashboardChart[];
  created_at: string;
  updated_at: string;
  /** 服务端裁决: 仅看板属主/管理员可写; 角色授予的可见权不含编辑权(缺省=不可写) */
  editable?: boolean;
  /** 双语：{field: {locale: text}}；编辑页 English 输入位绑这里，中文事实源仍走 name/description */
  i18n?: Record<string, any> | string;
  /** 英文界面下后端把中文事实源挪到 *_zh，避免英文界面保存把英文写进中文列（不可逆污染） */
  name_zh?: string;
  description_zh?: string;
  params_zh?: DashboardParam[];
  filters_zh?: Record<string, any>;
  /** 英文界面下未命中的字段清单（编辑页据此标『待补英文』） */
  i18n_fallback_fields?: string[];
  label_map_error?: string;
}

export const DASHBOARD_STATUS_MAP: Record<DashboardStatus, { label: string; color: string }> = {
  designing: { label: '设计中', color: 'text-blue-500 bg-blue-500/10 border-blue-500/20' },
  enabled: { label: '已启用', color: 'text-green-500 bg-green-500/10 border-green-500/20' },
  closed: { label: '已关闭', color: 'text-gray-500 bg-gray-500/10 border-gray-500/20' },
};

/**
 * 可重查询的数据图表（刷新/查询按钮的作用范围）。
 * - 控件类 widget_* 无取数语义，不参与；
 * - 挂数据集（source_type='dataset'）与 AS-BOT 设计图（config.as_bot_design）同样要参与：
 *   它们在库里不存 sql_query（SQL 由服务端按数据集/设计生成），历史缺陷是过滤只认
 *   sql_query/semantic_query，于是这两类图点刷新永远没反应；
 * - 模板样式示例图（未绑源）由服务端原样回读演示缓存，前端不发起无效查询。
 */
export function isRefreshableDataChart(chart: {
  chart_type?: string; sql_query?: string | null; can_refresh?: boolean;
  semantic_query?: Record<string, any> | null;
  source_type?: string; source_id?: number | null; config?: Record<string, any>;
}): boolean {
  if (!chart || String(chart.chart_type || '').startsWith('widget_')) return false;
  if (chart.source_type === 'dataset' && chart.source_id) return true;
  if (chart.config?.as_bot_design) return true;
  if (isDemoChart(chart) && !chart.source_id) return false;
  if (chart.can_refresh === true) return true;
  return !!(chart.sql_query || chart.semantic_query);
}

/** 单图重查询参数：dashboardId 必须显式（宿主可同时挂着多个看板，见 refreshSingleChart） */
export interface ChartRefreshExtra {
  dashboardId?: number;
  /** 诊断文案用的业务名：宿主未登记看板时也能报出图名而非裸 id */
  chartName?: string;
  /** 每页行数（服务端硬上限 100）与页号（从 1 起）：表值图真分页的两个参数 */
  page_size?: number;
  page_num?: number;
  // 没有 offset / count_sql：偏移量与行总数均由服务端算，
  // 前端递交 SQL或扫行起点等于开第二取数通道（2026-11-06 随图表自带 SQL 一同下线）
}

export interface ChartParamUnbound {
  key: string;
  label: string;
  kind?: string;
  /** 本数据集里这个逻辑参数落到的变量名（控件常用 bind_param 直绑它们，匹配业务名要靠这一列） */
  vars?: string[];
  /** 区间只给到一端：另一端按数据集默认值凑，口径不完整 */
  partial?: boolean;
}

export interface ChartParamDiagnostic {
  unbound: ChartParamUnbound[];
  notes: string[];
  /** 本次取数未完成的可读原因（数据源并发排队超限 / 超时 / 请求未完成）。
   *
   * 为什么不能只弹 toast：整板刷新是 N 张图，toast 刷屏后消失，而图上留着的还是旧数——
   * 用户读到的是“没变化”，不是“在排队、请稍后重试”。卡片留一个可见标记才算显式暴露
   * （no-silent-degradation）；下一次取数成功后由 `diag` 整体覆盖自动清掉。 */
  notice?: string;
}

/** 把取数未完成的原因挂到该图诊断上（保留参数诊断的其他字段，不相互擦除）。 */
function withChartNotice(
  current: Record<number, ChartParamDiagnostic>, chartId: number, message: string,
): Record<number, ChartParamDiagnostic> {
  const prev = current[chartId];
  return {
    ...current,
    [chartId]: { unbound: prev?.unbound || [], notes: prev?.notes || [], notice: message },
  };
}

/** 从 data_cache JSON 里取参数落地诊断。
 *
 * 整板刷新在 worker 里跑，浏览器拿不到当次响应；服务端已把 `unbound_params` / `param_notes`
 * 随首屏缓存一起落库（`_paging_extra`），这里读回来才能在图卡上亮出“参数没给值、正按
 * 数据集默认口径出数”的角标 —— 否则整板刷新后图全 0 也只是“成功”（no-silent-degradation）。
 */
function diagOfCache(raw: string | null | undefined): ChartParamDiagnostic {
  if (!raw) return { unbound: [], notes: [] };
  try {
    const data = JSON.parse(raw);
    return {
      unbound: Array.isArray(data?.unbound_params) ? data.unbound_params : [],
      notes: Array.isArray(data?.param_notes) ? data.param_notes : [],
    };
  } catch {
    return { unbound: [], notes: [] };
  }
}

/** 从查询池回传的失败负载里取服务端给用户的文案（axios `error.response.data.detail`）。
 *
 * `chartQueryPool.run()` 永不 reject，HTTP 4xx 是以 `{ok:false, reason:'error', error}` 回传的；
 * 不拆这一层就只能对用户说“刷新失败”，把服务端的可操作原因（数据源并发排队请稍后重试 /
 * 请收窄时间窗 / 表不存在）全部弄丢（no-silent-degradation：可诊断）。
 */
function serverDetailOf(err: unknown): string {
  return String((err as any)?.response?.data?.detail || '');
}

/** 管理页清单筛选：全部下推服务端 SQL（前端不再持有全量，本地 filter 会让 total 与清单口径分裂） */
export interface DashboardListFilters {
  search?: string;
  status?: string;
  tags?: string[];
  favoritesOnly?: boolean;
}

interface DashboardState {
  dashboards: Dashboard[];
  /** 清单档位：full = 整份在手（编辑器切板/下钻选择器），page = 服务端真分页（系统配置-看板管理页） */
  listMode: 'full' | 'page';
  /** 分页档的服务端过滤后总数（计数与分页条都只能用它，不得用当前页长度充数） */
  listTotal: number;
  listPage: number;
  listPageSize: number;
  listFilters: DashboardListFilters;
  currentId: number | null;
  currentWorkspaceId: number;
  loading: boolean;
  error: string | null;
  globalFilters: Record<string, any>;
  crossFilters: any[];
  favorites: number[];
  paramValues: Record<string, any>;
  pageParams: PageParam[];
  pageParamValues: Record<string, any>;
  refreshing: boolean;
  refreshingChartIds: Set<number>;
  /**
   * 整板**服务端**刷新进行中的看板 id（顶栏「刷新数据」→ 后端异步任务）。
   * 任务在服务端跑、不再逐图发浏览器请求，若图面毫无反应，用户会以为"点了没反应"
   * —— 图表卡片的单独刷新按钮据此同步转动（反馈是状态展示，不是逐图查询）。
   */
  refreshingBoardIds: Set<number>;
  /**
   * 整板刷新中**本图已拿到本次结果**的 chartId（worker 逐图写缓存，页面轮询落进度）。
   * 图面据此撤掉"正在刷新"蒙层：谁先跑完谁先显示，而不是整板跑完一起换。
   * 发起新一轮整板刷新时清空（进度从零开始）。
   */
  boardRefreshedIds: Set<number>;
  /**
   * 实时取数覆盖层（chartId -> data_cache JSON）。
   * 图表数据有四个渲染面（编辑器 / 看板浏览页 / 大屏播放 / 弹窗页），后三者把 GET
   * 到的看板详情存在各自组件里；刷新结果只写 dashboards 时它们读不到，按钮点了
   * 像没反应（只回缓存）。覆盖层按全局唯一 chartId 存放，卡片订阅它即可全场景一致。
   */
  chartCache: Record<number, string>;
  /**
   * 参数落地诊断（chartId -> 服务端 bound_args 的回传）：本图数据集声明了入参、
   * 而看板没给值时，取数会按数据集自身默认口径出数 —— 这是"看着被筛过其实没筛"，
   * 必须在图卡上看得见（2026-11-06 收口，替代过去静默丢弃的行为）。
   */
  paramDiagnostics: Record<number, ChartParamDiagnostic>;

  reset: () => void;
  loadDashboards: (workspaceId?: number) => Promise<void>;
  /** 服务端真分页取当前页（筛选/搜索/页号/页大小都由参数下推，不在本地二次过滤） */
  loadDashboardPage: (opts?: { workspaceId?: number; page?: number; pageSize?: number; filters?: DashboardListFilters }) => Promise<void>;
  /** 写操作后的统一重取：按当前档位分派，管理页分页态不再拉全量 */
  reloadList: (workspaceId?: number) => Promise<void>;
  /** 标签候选（分页后前端不持有全量，无法就地求并集） */
  loadDashboardTags: (workspaceId?: number) => Promise<string[]>;
  /** 上移/下移：服务端在同口径排序里找相邻行交换 sort_order（跨页也成立） */
  moveDashboard: (id: number, direction: -1 | 1) => Promise<{ moved: boolean; message?: string }>;
  setCurrent: (id: number | null) => void;
  createDashboard: (name: string, workspaceId?: number, extra?: { description?: string; i18n?: Record<string, Record<string, string>> }) => Promise<number>;
  updateDashboard: (id: number, data: Partial<Dashboard>, deferReload?: boolean) => Promise<void>;
  deleteDashboard: (id: number) => Promise<void>;
  copyDashboard: (id: number) => Promise<void>;
  setDefault: (id: number) => Promise<void>;
  addChart: (dashboardId: number, chart: Partial<DashboardChart>, deferReload?: boolean) => Promise<number>;
  updateChart: (dashboardId: number, chartId: number, data: Partial<DashboardChart>, deferReload?: boolean) => Promise<void>;
  deleteChart: (dashboardId: number, chartId: number, deferReload?: boolean) => Promise<void>;
  saveLayout: (dashboardId: number, layouts: { chart_id: number; position: any }[]) => Promise<void>;
  /** 宿主页面（看板浏览页 / 大屏）登记当前看板：图表重查询、参数栏、查询与导出控件都以 store 为唯一通道 */
  adoptDashboard: (dashboard: Dashboard) => void;
  setGlobalFilters: (filters: Record<string, any>) => void;
  setCrossFilters: (filters: any[]) => void;
  toggleFavorite: (dashboardId: number) => void;
  createFromTemplate: (template: any) => Promise<number>;
  setParamValue: (name: string, value: any) => void;
  setPageParams: (params: PageParam[]) => void;
  setPageParamValue: (name: string, value: any) => void;
  initPageParamValues: () => void;
  /**
   * 重置看板参数的**唯一口径**（顶栏「重置」与画布 `widget_reset` 共用）：
   * 把本看板全部参数键恢复声明默认值，`paramValues` 与 `pageParamValues`
   * **两个命名空间一起清**，然后重查。
   *
   * 历史缺陷：`widget_reset` 只写 `paramValues`，而下发时 `{ ...paramValues, ...pageParamValues }`
   * 让同名键被 `pageParamValues` 覆盖 → 按了“重置”取数仍按旧区间（空承诺）。
   */
  resetParams: (dashboardId?: number) => Promise<boolean>;
  refreshCharts: (dashboardId?: number, charts?: DashboardChart[]) => Promise<boolean>;
  refreshSingleChart: (chartId: number, extra?: ChartRefreshExtra) => Promise<boolean>;
  /** 顶栏整板刷新的置位/清除：图面据此显示"正在刷新"，与服务端任务同起同落 */
  setBoardRefreshing: (dashboardId: number, on: boolean) => void;
  /**
   * 整板刷新的**渐进式落图**：把 worker 已写完缓存的图先挂到实时覆盖层。
   *
   * 整板刷新是服务端任务（逐图取数、逐图写缓存），过去页面只在 run 终态重载一次载荷，
   * 25 张图 40~60 秒的等待里图面一动不动，用户以为卡死（2026-12-07 反馈）。
   * 这里按 run 进度把已完成的图先画出来；终态重载后由 adoptDashboard 统一采纳并清覆盖层。
   */
  applyBoardRefreshCharts: (dashboardId: number, charts: Array<{ id: number; data_cache?: string | null }>) => void;
  /** 退出页面 / 切换看板时调用：未执行的图表查询直接丢弃，执行中的直接中止 */
  cancelChartRefresh: () => void;
}

let loadVersion = 0;
let pageVersion = 0;
let sessionVersion = 0;
const refreshVersions = new Map<number, number>();
const inflightEmbedRefreshes = new Map<string, Promise<any>>();

// 与后端 dashboard_service._QUERY_CONFIG_KEYS 同口径：只有这些 config 键参与取数口径，
// yCol/标题/颜色等纯展示键不参与（同一数据集的多张 KPI 卡正是展示键不同、取数口径相同）。
const DATASET_QUERY_CONFIG_KEYS = [
  'pageSize', 'limit', 'filters', 'order', 'dimensions', 'measures', 'metrics',
  'datasource', 'datasource_id', 'as_bot_design',
  'time_window', 'time_column', 'time_grain', 'time_range', 'time_start', 'time_end',
];

function stableJsonOf(value: any): string {
  if (value === undefined) return 'null';
  if (Array.isArray(value)) return `[${value.map(stableJsonOf).join(',')}]`;
  if (value && typeof value === 'object') {
    return `{${Object.keys(value).sort().map(k => `${JSON.stringify(k)}:${stableJsonOf(value[k])}`).join(',')}}`;
  }
  return JSON.stringify(value);
}

function isEmbedPageLocation(): boolean {
  if (typeof window === 'undefined') return false;
  const p = window.location.pathname || '';
  return p === '/embed' || p === '/embed.html' || p.startsWith('/embed/');
}

/** 嵌入单图在飞合并键：只覆盖普通数据集图（排除演示图 / AS-BOT 设计图 / 非 dataset 源）。 */
export function embedDatasetRefreshKey(
  chart: DashboardChart, dashId: number, body: any, session: number,
): string | null {
  if (String(chart.source_type || '') !== 'dataset' || !chart.source_id || isDemoChart(chart)) return null;
  const raw = chart.config as any;
  let cfg: Record<string, any> = raw || {};
  if (typeof raw === 'string') {
    try { cfg = JSON.parse(raw) || {}; } catch { cfg = {}; }
  }
  if (cfg.as_bot_design) return null;
  const cfgView: Record<string, any> = {};
  for (const k of DATASET_QUERY_CONFIG_KEYS) if (cfg[k] !== undefined) cfgView[k] = cfg[k];
  return stableJsonOf({
    session, dashId: Number(dashId), sourceId: Number(chart.source_id),
    chartType: chart.chart_type || '', querySource: chart.query_source || '',
    semanticQuery: chart.semantic_query || null, sqlQuery: chart.sql_query || '',
    cfg: cfgView, body: body || {},
  });
}

/** 看板标签归一：后端新接口回数组，但旧进程/缓存/JSON 文本列可能回字符串（甚至 '[]'），
 *  在入 store 的唯一收口处统一成干净字符串数组——否则管理页 `.forEach/.includes/.slice` 直接崩。 */
const toTags = (value: unknown): string[] => {
  let parsed: unknown = value;
  if (typeof value === 'string') {
    try { parsed = JSON.parse(value); } catch { parsed = value.trim() ? [value] : []; }
  }
  if (!Array.isArray(parsed)) return [];
  const out: string[] = [];
  for (const item of parsed) { const s = String(item ?? '').trim(); if (s && !out.includes(s)) out.push(s); }
  return out;
};

/** 接口返回的看板归一为 store 形状（历史字段 pageParams 藏在 filters 里，两处同一口径） */
export const normalizeDashboard = (d: Dashboard): Dashboard => ({
  ...d,
  i18n: parseI18nBlob(d.i18n),
  filters: d.filters || {},
  charts: (d.charts || []).map(c => ({
    ...c,
    i18n: parseI18nBlob(c.i18n),
    label_map: c.label_map && typeof c.label_map === 'object' ? c.label_map : undefined,
  })),
  page_params: d.page_params || d.filters?.pageParams || [],
  tags: toTags(d.tags),
});

/** 诊断文案前缀：优先业务名，不退化成裸 id（ui-resource-display.md） */
const chartLabel = (chartId: number, name?: string) => (name ? `「${name}」` : `图表 ${chartId}`);

/** 分页清单默认档位：与 PaginationBar 的 DEFAULT_PAGE_SIZE 同值，reset 时必须一并恢复（否则档位跨会话串味） */
const DEFAULT_LIST_PAGE_SIZE = 20;

export const useDashboardStore = create<DashboardState>((set, get) => ({
  dashboards: [],
  listMode: 'full',
  listTotal: 0,
  listPage: 1,
  listPageSize: DEFAULT_LIST_PAGE_SIZE,
  listFilters: {},
  currentId: null,
  currentWorkspaceId: 0,
  loading: false,
  error: null,
  globalFilters: {},
  crossFilters: [],
  favorites: (() => {
    try {
      const saved = localStorage.getItem('dashboard_favorites');
      return saved ? JSON.parse(saved) : [];
    } catch {
      return [];
    }
  })(),
  paramValues: {},
  pageParams: [],
  pageParamValues: {},
  refreshing: false,
  refreshingChartIds: new Set(),
  refreshingBoardIds: new Set(),
  boardRefreshedIds: new Set(),
  chartCache: {},
  paramDiagnostics: {},

  reset: () => {
    // 登出 / 切换工作空间：先终止未完成的图表查询，再推进会话版本
    chartQueryPool.cancelAll();
    ++loadVersion; ++pageVersion; ++sessionVersion; refreshVersions.clear();
    inflightEmbedRefreshes.clear();
    set({ dashboards: [], listMode: 'full', listTotal: 0, listPage: 1, listPageSize: DEFAULT_LIST_PAGE_SIZE,
      listFilters: {},
      currentId: null, currentWorkspaceId: 0, loading: false, error: null,
      globalFilters: {}, crossFilters: [], paramValues: {}, pageParams: [], pageParamValues: {}, refreshing: false,
      refreshingChartIds: new Set(), refreshingBoardIds: new Set(), boardRefreshedIds: new Set(),
      chartCache: {}, paramDiagnostics: {} });
  },

  loadDashboards: async (workspaceId?: number) => {
    // Remember workspace context so subsequent operations reload the correct scope
    const wsId = workspaceId ?? get().currentWorkspaceId ?? 0;
    const version = ++loadVersion;
    if (wsId !== get().currentWorkspaceId) { set({ dashboards: [] }); get().setCurrent(null); }
    set({ loading: true, error: null, currentWorkspaceId: wsId, listMode: 'full' });
    try {
      const params = wsId ? `?workspace_id=${wsId}` : '';
      const { data } = await client.get(`/dashboard/${params}`);
      if (version !== loadVersion) return;
      if (!Array.isArray(data)) throw new Error('仪表盘接口格式错误');
      const dashboards = data.map((d: Dashboard) => normalizeDashboard(d));
      set({ dashboards, listTotal: dashboards.length });
      const state = get();
      if (!dashboards.some(d => d.id === state.currentId)) {
        const defaultDb = dashboards.find(d => d.is_default);
        get().setCurrent(defaultDb?.id || dashboards[0]?.id || null);
      }
    } catch {
      if (version === loadVersion) set({ error: '看板加载失败，已保留本地已确认的数据，请重试' });
    } finally {
      if (version === loadVersion) set({ loading: false });
    }
  },

  loadDashboardPage: async (opts = {}) => {
    const wsId = opts.workspaceId ?? get().currentWorkspaceId ?? 0;
    const filters = opts.filters ?? get().listFilters;
    const pageSize = opts.pageSize ?? get().listPageSize;
    const page = Math.max(1, opts.page ?? get().listPage);
    const version = ++pageVersion;
    if (wsId !== get().currentWorkspaceId) set({ dashboards: [] });
    set({ listMode: 'page', loading: true, error: null, currentWorkspaceId: wsId,
      listFilters: filters, listPageSize: pageSize, listPage: page });
    // 仅收藏：收藏表是浏览器 localStorage（后端无表），本地一条都没有就是空清单，不必发请求
    if (filters.favoritesOnly && !get().favorites.length) {
      set({ dashboards: [], listTotal: 0, loading: false });
      return;
    }
    const query = new URLSearchParams({ page: String(page), page_size: String(pageSize) });
    if (wsId) query.set('workspace_id', String(wsId));
    if (filters.search?.trim()) query.set('search', filters.search.trim());
    if (filters.status && filters.status !== 'all') query.set('status', filters.status);
    if (filters.tags?.length) query.set('tags', filters.tags.join(','));
    if (filters.favoritesOnly) query.set('favorite_ids', get().favorites.join(','));
    try {
      const { data } = await client.get(`/dashboard/?${query.toString()}`);
      if (version !== pageVersion) return;
      const envelope = data as unknown as { items?: Dashboard[]; total?: number };
      if (!Array.isArray(envelope?.items)) throw new Error('仪表盘分页接口格式错误');
      const total = Number(envelope.total) || 0;
      const items = envelope.items!.map(normalizeDashboard);
      const lastPage = Math.max(1, Math.ceil(total / pageSize));
      // 当前页被删空（末页越界）→ 收敛到最后一个有效页重取，不停在空白页
      if (!items.length && page > lastPage) {
        await get().loadDashboardPage({ ...opts, page: lastPage });
        return;
      }
      set({ dashboards: items, listTotal: total, listPage: Math.min(page, lastPage) });
    } catch {
      if (version === pageVersion) set({ error: '看板加载失败，已保留本地已确认的数据，请重试' });
    } finally {
      if (version === pageVersion) set({ loading: false });
    }
  },

  reloadList: async (workspaceId?: number) => {
    if (get().listMode === 'page') {
      await get().loadDashboardPage(workspaceId !== undefined ? { workspaceId } : {});
    } else {
      await get().loadDashboards(workspaceId);
    }
  },

  loadDashboardTags: async (workspaceId?: number) => {
    const wsId = workspaceId ?? get().currentWorkspaceId ?? 0;
    const { data } = await client.get(`/dashboard/tags${wsId ? `?workspace_id=${wsId}` : ''}`);
    return Array.isArray(data) ? data.map(String) : [];
  },

  moveDashboard: async (id, direction) => {
    try {
      const { data } = await client.post('/dashboard/move', { dashboard_id: id, direction });
      if (data?.moved) await get().reloadList();
      return { moved: !!data?.moved };
    } catch (e: any) {
      // 边界/置顶区/权限拒绝都要原样到达用户（服务端 409/403 的 detail 即可读原因）
      return { moved: false, message: e?.response?.data?.detail || e?.message || '看板移动失败' };
    }
  },

  setCurrent: (id) => {
    if (get().currentId === id) return;
    // 切换看板：上一块板的排队/在跑查询直接丢弃与中止（接口注释既定语义），
    // 否则轮播或切板后旧查询会继续占用图表查询池的槽位。
    get().cancelChartRefresh();
    const dashboard = get().dashboards.find(d => d.id === id);
    const pageParams = dashboard?.page_params || [];
    const pageParamValues: Record<string, any> = {};
    for (const p of pageParams) {
      pageParamValues[p.name] = p.default ?? '';
    }
    set({
      currentId: id,
      paramValues: Object.fromEntries((dashboard?.params || []).map(p => [p.name, p.default ?? ''])),
      globalFilters: {},
      crossFilters: [],
      pageParams,
      pageParamValues,
      refreshing: false,
    });
  },

  createDashboard: async (name, workspaceId, extra) => {
    const wsId = workspaceId || get().currentWorkspaceId || 0;
    const body: Record<string, any> = { name, workspace_id: wsId };
    // 双语：只有非空才带上（避免把空串写进 description/i18n 覆盖已有值）
    if (extra?.description) body.description = extra.description;
    if (extra?.i18n && Object.keys(extra.i18n).length) body.i18n = extra.i18n;
    const { data } = await client.post('/dashboard/', body);
    invalidateCatalogCache();
    await get().reloadList(wsId);
    get().setCurrent(data.id);
    return data.id;
  },

  updateDashboard: async (id, updates, deferReload = false) => {
    const { page_params, ...payload } = updates;
    if (page_params !== undefined) payload.filters = { ...(updates.filters || get().dashboards.find(d => d.id === id)?.filters || {}), pageParams: page_params };
    await client.put(`/dashboard/${id}`, payload);
    invalidateCatalogCache();
    set(state => ({ dashboards: state.dashboards.map(d => d.id === id ? { ...d, ...updates, ...payload } : d) }));
    if (get().currentId === id && page_params !== undefined) get().setPageParams(page_params);
    if (!deferReload) await get().reloadList(get().currentWorkspaceId);
  },

  deleteDashboard: async (id) => {
    await client.delete(`/dashboard/${id}`);
    invalidateCatalogCache();
    const state = get();
    const remaining = state.dashboards.filter(d => d.id !== id);
    set({ dashboards: remaining });
    if (state.currentId === id) get().setCurrent(remaining[0]?.id ?? null);
    await get().reloadList(get().currentWorkspaceId);
  },

  copyDashboard: async (id) => {
    const { data } = await client.post(`/dashboard/${id}/copy`);
    invalidateCatalogCache();
    await get().reloadList(get().currentWorkspaceId);
    get().setCurrent(data.id);
    toast.success('仪表盘已拷贝');
  },

  setDefault: async (id) => {
    await client.put(`/dashboard/${id}`, { is_default: true });
    invalidateCatalogCache();
    await get().reloadList(get().currentWorkspaceId);
  },

  addChart: async (dashboardId, chart, deferReload = false) => {
    const { data } = await client.post(`/dashboard/${dashboardId}/charts`, chart);
    invalidateCatalogCache();
    const id = Number(data.id);
    if (!Number.isSafeInteger(id) || id <= 0) throw new Error('新增图表未返回有效 ID');
    set(state => ({ dashboards: state.dashboards.map(d => d.id === dashboardId
      ? { ...d, charts: [...d.charts, { ...chart, id, dashboard_id: dashboardId } as DashboardChart] } : d) }));
    if (!deferReload) await get().reloadList(get().currentWorkspaceId);
    return id;
  },

  updateChart: async (dashboardId, chartId, data, deferReload = false) => {
    await client.put(`/dashboard/${dashboardId}/charts/${chartId}`, data);
    invalidateCatalogCache();
    set(state => ({ dashboards: state.dashboards.map(d => d.id === dashboardId
      ? { ...d, charts: d.charts.map(c => c.id === chartId ? { ...c, ...data } : c) } : d) }));
    if (!deferReload) await get().reloadList(get().currentWorkspaceId);
  },

  deleteChart: async (dashboardId, chartId, deferReload = false) => {
    await client.delete(`/dashboard/${dashboardId}/charts/${chartId}`);
    invalidateCatalogCache();
    set(state => ({ dashboards: state.dashboards.map(d => d.id === dashboardId
      ? { ...d, charts: d.charts.filter(c => c.id !== chartId) } : d) }));
    if (!deferReload) await get().reloadList(get().currentWorkspaceId);
  },

  saveLayout: async (dashboardId, layouts) => {
    await client.put(`/dashboard/${dashboardId}/layout`, { layouts });
    invalidateCatalogCache();
    set(state => ({
      dashboards: state.dashboards.map(d => {
        if (d.id !== dashboardId) return d;
        return {
          ...d,
          charts: d.charts.map(c => {
            const layout = layouts.find(l => l.chart_id === c.id);
            return layout ? { ...c, position: layout.position } : c;
          }),
        };
      }),
    }));
  },

  adoptDashboard: (dashboard) => {
    if (!dashboard?.id) return;
    const normalized = normalizeDashboard(dashboard);
    // 新载荷里的 data_cache 是**落库口径**（刚打开看板 / 整板刷新刚写完）：
    // 这块板图上的临时查询覆盖层必须随之作废，否则覆盖层继续盖住新数据——
    // 用户点了「刷新」看到的还是上一次临时查询的结果（看起来刷新没生效）。
    const ids = new Set(normalized.charts.map(c => c.id));
    set(state => {
      // 诊断同样按本板重建：落库口径是唯一权威，上一轮临时查询留下的角标
      // （含“取数未完成”notice）不得继续挂在刚刷完的图上
      const paramDiagnostics = { ...state.paramDiagnostics };
      for (const c of normalized.charts) paramDiagnostics[c.id] = diagOfCache(c.data_cache);
      return {
        dashboards: state.dashboards.some(d => d.id === normalized.id)
          ? state.dashboards.map(d => (d.id === normalized.id ? normalized : d))
          : [...state.dashboards, normalized],
        chartCache: Object.fromEntries(
          Object.entries(state.chartCache).filter(([k]) => !ids.has(Number(k)))),
        paramDiagnostics,
      };
    });
    // 登记为当前看板：参数栏(DashboardRuntimeParams)、查询按钮、导出控件都以 currentId 为上下文。
    // 浏览页/大屏此前不登记，导致参数栏整块不渲染、控件按钮点了没反应。
    get().setCurrent(normalized.id);
  },

  setGlobalFilters: (filters) => set({ globalFilters: filters }),

  setCrossFilters: (filters) => set({ crossFilters: filters }),

  toggleFavorite: (dashboardId) => {
    const { favorites } = get();
    const newFavorites = favorites.includes(dashboardId)
      ? favorites.filter(id => id !== dashboardId)
      : [...favorites, dashboardId];
    localStorage.setItem('dashboard_favorites', JSON.stringify(newFavorites));
    set({ favorites: newFavorites });
  },

  setParamValue: (name, value) => {
    set(state => ({ paramValues: { ...state.paramValues, [name]: value } }));
  },

  setPageParams: (params) => {
    set({ pageParams: params });
    const currentValues = get().pageParamValues;
    const newValues: Record<string, any> = { ...currentValues };
    for (const p of params) {
      if (newValues[p.name] === undefined || newValues[p.name] === null) {
        newValues[p.name] = p.default ?? '';
      }
    }
    set({ pageParamValues: newValues });
  },

  setPageParamValue: (name, value) => {
    set(state => ({ pageParamValues: { ...state.pageParamValues, [name]: value } }));
  },

  initPageParamValues: () => {
    const { pageParams, pageParamValues } = get();
    const newValues: Record<string, any> = { ...pageParamValues };
    for (const p of pageParams) {
      if (newValues[p.name] === undefined || newValues[p.name] === null) {
        newValues[p.name] = p.default ?? '';
      }
    }
    set({ pageParamValues: newValues });
  },

  resetParams: async (dashboardId) => {
    // 看板 id 显式解析（与 refreshCharts 同口径）：浏览页/大屏可能同时呈现多个看板，
    // 只读全局 currentId 会把“重置”打到错的看板上（看上去按了没反应）
    const dashId = Number(dashboardId) || get().currentId || 0;
    const dash = get().dashboards.find(d => d.id === dashId);
    if (!dash) {
      toast.error('重置未发起：看板数据尚未加载完成，请稍后重试');
      return false;
    }
    const declared: Record<string, any> = {};
    for (const p of [...(dash.params || []), ...(dash.page_params || [])]) declared[p.name] = p.default ?? '';
    // 键集合 = 参数定义 ∪ 当前已存值 ∪ 画布控件绑定的键（含 bind_param 拆出的变量名）：
    // 少一类就会“重置不干净”（控件写了值但参数定义里没这个键是常态）
    const keys = new Set<string>([
      ...Object.keys(declared), ...Object.keys(get().paramValues),
      ...Object.keys(get().pageParamValues), ...boundParamKeys(dash.charts || []),
    ]);
    const values: Record<string, any> = {}, pageValues: Record<string, any> = {};
    for (const k of keys) { values[k] = declared[k] ?? ''; pageValues[k] = declared[k] ?? ''; }
    set({ paramValues: values, pageParamValues: pageValues });
    return get().refreshCharts(dashId);
  },

  refreshCharts: async (dashboardId, charts) => {
    // 看板 id 显式解析：浏览页/大屏/弹窗页可能同时呈现多个看板的图表，只读全局 currentId
    // 会让"非当前看板"的刷新静默 no-op（用户看到的就是"点了没反应、只回缓存"）。
    const dashId = Number(dashboardId) || get().currentId || 0;
    if (!dashId) {
      // 上下文缺失时不得静默返回，必须提醒用户这次没有发起查询（no-silent-degradation）
      toast.error('刷新未发起：看板数据尚未加载完成，请稍后重试');
      return false;
    }
    const list = charts ?? get().dashboards.find(d => d.id === dashId)?.charts ?? [];
    const targets = list.filter(isRefreshableDataChart);
    // 纯控件看板没有可重查询的图表：不算失败，但也不谎称重新取了数
    if (!targets.length) return true;
    // Promise.all 仍是“全部完成才算成功”，但实际并发由 chartQueryPool 收敛到 4，
    // 不会再把浏览器每源连接打满而卡住其他功能的请求
    const results = await Promise.all(targets.map(c => {
      const cfg = c.config || {};
      // 表值图恒定按页取数：整板重查回到首页，不逐图带页参也得把默认页大小递上去
      // （服务端也会按图表配置兜底，两边同一口径，不靠其中一边猜）
      if (c.chart_type === 'table_value') {
        return get().refreshSingleChart(c.id, {
          dashboardId: dashId, chartName: c.name,
          page_size: pageSizeOf(cfg), page_num: 1,
        });
      }
      return get().refreshSingleChart(c.id, { dashboardId: dashId, chartName: c.name });
    }));
    return results.every(Boolean);
  },

  cancelChartRefresh: () => {
    // 未执行的排队查询直接丢弃、执行中的直接中止；同时推进会话版本，
    // 避免取消后仍有迟到响应写回已离开的看板
    chartQueryPool.cancelAll();
    ++sessionVersion;
    refreshVersions.clear();
    inflightEmbedRefreshes.clear();
    set({ refreshing: false, refreshingChartIds: new Set() });
  },

  setBoardRefreshing: (dashboardId, on) => {
    const id = Number(dashboardId) || 0;
    if (!id) return;
    set(state => {
      const ids = new Set(state.refreshingBoardIds);
      if (on) ids.add(id); else ids.delete(id);
      // 新一轮整板刷新从"零进度"开始：上一轮已完成的图不得继续免蒙层
      return on
        ? { refreshingBoardIds: ids, boardRefreshedIds: new Set<number>() }
        : { refreshingBoardIds: ids };
    });
  },

  applyBoardRefreshCharts: (dashboardId, charts) => {
    const board = get().dashboards.find(d => d.id === Number(dashboardId));
    // 只认本板图表（防御：缓存/路由串板时不得把别的看板数据塞进覆盖层）；
    // 看板尚未登记进 store 时不做白名单，服务端已按 dashboard_id 筛过
    const allow = board ? new Set(board.charts.map(c => c.id)) : null;
    const finished = (charts || []).filter(c => c && Number(c.id) > 0
      && typeof c.data_cache === 'string' && !!c.data_cache
      && (!allow || allow.has(Number(c.id))));
    if (!finished.length) return;
    set(state => {
      const chartCache = { ...state.chartCache };
      const boardRefreshedIds = new Set(state.boardRefreshedIds);
      const paramDiagnostics = { ...state.paramDiagnostics };
      for (const c of finished) {
        const id = Number(c.id);
        chartCache[id] = c.data_cache as string;
        // 记为"本次整板刷新已完成"：图面立刻撤掉刷新蒙层，谁先跑完谁先显示
        boardRefreshedIds.add(id);
        // 诊断随覆盖层一起换：整板刷新同样可能“取数成功但参数没绑上”，
        // 不写它图卡上就看不到“正按数据集默认口径出数”的角标
        paramDiagnostics[id] = diagOfCache(c.data_cache as string);
      }
      return { chartCache, boardRefreshedIds, paramDiagnostics };
    });
  },

  refreshSingleChart: async (chartId, extra?) => {
    const dashId = Number(extra?.dashboardId) || get().currentId || 0;
    if (!dashId) {
      toast.error(`${chartLabel(chartId, extra?.chartName)}未发起查询：看板数据尚未加载完成，请稍后重试`);
      return false;
    }
    const session = sessionVersion;
    const version = (refreshVersions.get(chartId) || 0) + 1;
    refreshVersions.set(chartId, version);
    set(state => {
      const ids = new Set(state.refreshingChartIds);
      ids.add(chartId);
      return { refreshingChartIds: ids, refreshing: true };
    });
    // 卡片可见标记：toast 会滑动消失而图上还是旧数，“在排队/请稍后重试”必须留在图卡上
    // （下一张图取数成功时 success 分支重建 diag，标记自动消失）
    const markNotice = (message: string) => {
      if (session !== sessionVersion) return;
      set(state => ({ paramDiagnostics: withChartNotice(state.paramDiagnostics, chartId, message) }));
    };
    try {
      const { paramValues, pageParamValues } = get();
      const body: any = { params: { ...paramValues, ...pageParamValues } };
      if (extra?.page_size != null) body.page_size = extra.page_size;
      if (extra?.page_num != null) body.page_num = extra.page_num;

      // 走图表查询专用池：渐进式（30 个图表也只同时跑 4 个，其余排队）、有超时、可随页面退出中止。
      // 嵌入页在进池前合并「同看板 + 同取数口径 + 同参数」的在飞请求（嵌入 persist_cache=False，
      // 不写服务端按图缓存，各图共享同一行列结果无旁路）：若放进池内再合并，空闲 follower 会占住
      // 前端 chartQueryPool 与后端 viz_query_pool 各 4 个 worker 空等，把其它数据集查询堵在队外。
      // 合并不缓存结果（Promise 落定即摘除）；每张卡仍各自写覆盖层/诊断并清理自身骨架状态。
      const runRequest = () => chartQueryPool.run(signal =>
        client.post(`/dashboard/${dashId}/charts/${chartId}/refresh`, body, { signal }).then(r => r.data));
      const chartMeta = get().dashboards.find(d => d.id === dashId)?.charts?.find(c => c.id === chartId);
      const dedupKey = (isEmbedPageLocation() && chartMeta)
        ? embedDatasetRefreshKey(chartMeta, dashId, body, session) : null;
      let result: any;
      if (dedupKey) {
        let shared = inflightEmbedRefreshes.get(dedupKey);
        if (!shared) {
          const tracked: Promise<any> = runRequest().finally(() => {
            if (inflightEmbedRefreshes.get(dedupKey) === tracked) inflightEmbedRefreshes.delete(dedupKey);
          });
          inflightEmbedRefreshes.set(dedupKey, tracked);
          shared = tracked;
        }
        result = await shared;
      } else {
        result = await runRequest();
      }
      if (!result.ok) {
        if (result.reason === 'cancelled') return false; // 退出页面是预期行为，不弹错
        if (session === sessionVersion) {
          const label = chartLabel(chartId, extra?.chartName);
          if (result.reason === 'timeout') {
            toast.error(`${label}查询超过 ${result.seconds} 秒未返回，已取消`);
            markNotice(`查询超过 ${result.seconds} 秒未返回，已取消；请重试或缩小时间范围`
              + "（数据源并发已满时也会先排队，排不到会提示稍后重试）");
          } else {
            // 被拒（权限/语法/容量排队）的原文在 error.response.data.detail：旧写法只说
            // “刷新失败”，把“请稍后重试”这类下一步弄丢了（池永不 reject，不走下面的 catch）
            const detail = serverDetailOf(result.error);
            const fallback = '刷新请求未完成（网络或服务不可用），请稍后重试';
            toast.error(detail ? `${label}刷新失败: ${detail}` : `${label}${fallback}`);
            markNotice(detail || fallback);
          }
        }
        return false;
      }
      const data = result.value;
      if (session !== sessionVersion || refreshVersions.get(chartId) !== version) return false;
      if (data && !data.error) {
        // 分页事实（total/paging/truncated）必须随覆盖层一起存：渲染面（浏览页/大屏/弹窗页）
        // 靠它判断“这是整页结果还是其中一页”，少了它就会把首页当成全量
        const cache: any = { columns: data.columns, rows: data.rows };
        if (data.total != null) cache.total = data.total;
        if (data.paging) cache.paging = data.paging;
        if (data.truncated) cache.truncated = true;
        // 「本次即全量」这条事实也要留在覆盖层：丢了它，切走再回来又会补一次无谓重查
        if (data.unpaged) cache.unpaged = true;
        // 字段显示格式随结果一次性下发；不写进覆盖层，首屏（不重查）就会比刷新后难看
        if (data.field_formats && Object.keys(data.field_formats).length) cache.field_formats = data.field_formats;
        const json = JSON.stringify(cache);
        const diag: ChartParamDiagnostic = {
          unbound: Array.isArray(data.unbound_params) ? data.unbound_params : [],
          notes: Array.isArray(data.param_notes) ? data.param_notes : [],
        };
        // 只写实时覆盖层：参数栏/控件上的「查询」是**用户临时查询**（服务端 persist_cache=False），
        // 不得回写 `dashboards[].charts[].data_cache` —— 那会把临时参数的结果带进看板数据（
        // 被编辑器保存时还可能落库），并把「更新于」/首屏缓存污染成临时口径。
        // 任何渲染面（浏览页/大屏/弹窗页/编辑器试跑）统一读 chartCache 覆盖层看即时结果。
        set(state => ({
          chartCache: { ...state.chartCache, [chartId]: json },
          // 无诊断也要清掉上一次的结果，否则改完参数后旧警告会一直挂着像"还没生效"
          paramDiagnostics: { ...state.paramDiagnostics, [chartId]: diag },
        }));
        return true;
      } else if (data?.error) {
        toast.error(`${chartLabel(chartId, extra?.chartName)}刷新失败: ${data.error}`);
        markNotice(String(data.error));   // 服务端已按错因给人话（含容量排队提示），不另写一套
      } else {
        toast.error(`${chartLabel(chartId, extra?.chartName)}未返回有效结果`);
        markNotice('未返回有效取数结果，请稍后重试');
      }
      return false;
    } catch (e: any) {
      const detail = String(e.response?.data?.detail || '');
      if (session === sessionVersion) {
        toast.error(detail || `${chartLabel(chartId, extra?.chartName)}刷新失败`);
        // 取数被拒（权限/语法/容量排队）的原文就在 detail 里：卡片上挂同一句，
        // 否则只看到“图没变”而不知道自己在等位
        markNotice(detail || '刷新失败，请稍后重试');
      }
      return false;
    } finally {
      if (session === sessionVersion && refreshVersions.get(chartId) === version) set(state => {
        const ids = new Set(state.refreshingChartIds);
        ids.delete(chartId);
        // refreshing = 是否还有图表在取数：宿主可能是浏览页/弹窗页，不能只数 currentId 名下的图
        return { refreshingChartIds: ids, refreshing: ids.size > 0 };
      });
    }
  },

  createFromTemplate: async (template) => {
    const { createDashboard, addChart, updateDashboard } = get();
    const dashboardId = await createDashboard(template.name);
    try {
      await updateDashboard(dashboardId, {
        description: template.description || '', filters: template.filters || {},
        params: template.params || [], page_params: template.page_params || template.filters?.pageParams || [], carousel_interval: template.carousel_interval || 0,
      }, true);
      for (const chart of template.charts || []) {
        // 样式模板与导入体走同一个入参组装口径（lib/dashboardDemo）：不携带 sql_query（服务端写入口已拒）、
        // 存量图的 data_cache 不由客户端重放注入（否则真实图会被误标成“演示数值”，护栏 §7）、
        // 遗留 config.sql / config.datasource_id 不回填。
        const payload = templateChartPayload(chart);
        await addChart(dashboardId, payload as Partial<DashboardChart>, true);
      }
    } finally {
      await get().reloadList(get().currentWorkspaceId);
    }
    return dashboardId;
  },
}));
