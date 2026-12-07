/**
 * 任务监控三页签「筛选 + 服务端真分页」回归（.qoder/rules/list-pagination-server-side.md）
 *
 * 关键判据：
 *  - 筛选/搜索/分页参数全部上送服务端，前端不 filter/slice（桩按服务端语义切片，前端只渲染当页）；
 *  - 分页条总数渲染自服务端 total（不是当前页条数）；
 *  - 改筛选 / 提交搜索一律回第 1 页（停在旧页码 + 新筛选会拿到错位清单）；
 *  - 关键词搜索防抖后才提交（逐字符打接口是缺陷）。
 */
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mockTasks = vi.fn();
const mockRuns = vi.fn();
const mockSync = vi.fn();

vi.mock('@/api/taskMonitor', () => ({
  fetchMonitorSummary: vi.fn(),
  listMonitoredTasks: (...a: any[]) => mockTasks(...a),
  stopMonitoredTask: vi.fn(),
  removeMonitoredTask: vi.fn(),
  pauseSystemJob: vi.fn(),
  listQueuedRuns: (...a: any[]) => mockRuns(...a),
  stopQueuedRun: vi.fn(),
  cleanupStaleRuns: vi.fn(),
  listMonitoredSyncTasks: (...a: any[]) => mockSync(...a),
  toggleMonitoredSyncTask: vi.fn(),
  stopMonitoredSyncTask: vi.fn(),
  removeMonitoredSyncTask: vi.fn(),
  listKbSyncState: vi.fn(),
  toggleDashboardRefresh: vi.fn(),
  triggerDashboardRefresh: vi.fn(),
  stopDashboardRefresh: vi.fn(),
}));

vi.mock('@/api/dag', () => ({
  dagApi: { listRuns: vi.fn().mockResolvedValue({ data: { items: [] } }) },
}));

vi.mock('@/lib/toast', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}));

import TaskMonitor from '../TaskMonitor';
import { fetchMonitorSummary, listKbSyncState } from '@/api/taskMonitor';

const task = (id: number) => ({
  kind: 'scheduled_task',
  task_id: id,
  name: `任务 ${id}`,
  description: '',
  schedule: '0 * * * *',
  task_type: 'query',
  source: 'user',
  removable: true,
  // 每 3 个里停用 1 个，让「状态」筛选有真实命中
  enabled: id % 3 !== 0,
  workspace_id: 0,
  ownership: 'owned',
  owner_name: 'admin',
  last_run_at: null,
  last_status: null,
  run_count: 0,
  active_runs: 0,
  stuck_runs: 0,
});

const ALL_TASKS = Array.from({ length: 25 }, (_, i) => task(25 - i));

const syncTask = (id: number) => ({
  id,
  name: `同步 ${id}`,
  description: '',
  sync_mode: 'full',
  source_type: 'mysql',
  target_type: 'doris',
  schedule_cron: null,
  is_active: id % 2 === 0 ? 1 : 0,
  last_run_at: null,
  last_status: null,
  run_count: 0,
  active_runs: 0,
});

const ALL_SYNC = Array.from({ length: 5 }, (_, i) => syncTask(5 - i));

/** 服务端语义桩：先按筛选过滤，再按 page/page_size 切片，total 为过滤后全量 */
function pageOf<T>(rows: T[], params: any, sizeKey: 'page_size' | 'size') {
  const size = Number(params?.[sizeKey]) || 20;
  const pg = Number(params?.page) || 1;
  const start = (pg - 1) * size;
  return { items: rows.slice(start, start + size), total: rows.length, page: pg, page_size: size };
}

const lastTasks = () => {
  const calls = mockTasks.mock.calls;
  return (calls[calls.length - 1]?.[0] || {}) as any;
};
const lastRuns = () => {
  const calls = mockRuns.mock.calls;
  return (calls[calls.length - 1]?.[0] || {}) as any;
};
const lastSync = () => {
  const calls = mockSync.mock.calls;
  return (calls[calls.length - 1]?.[0] || {}) as any;
};

/** 打开第 n 个下拉并选中第 m 个选项（按下标定位，不依赖文案，避免语言包缺键时用例失真） */
async function pickOption(nth: number, optIdx: number) {
  await userEvent.click(screen.getAllByRole('combobox')[nth]);
  const options = await screen.findAllByRole('option');
  await userEvent.click(options[optIdx]);
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchMonitorSummary).mockResolvedValue({
    scheduled_tasks: { total: 1, active: 1, unclaimed: 0 },
    system_jobs: { total: 1, paused: 0 },
    runs: { active: 0, stuck: 0, failed_total: 0, timeout_total: 0, by_kind: {} },
    sync_tasks: { total: 5, active: 3 },
    dashboard_refresh_tasks: { total: 0, active: 0 },
  } as never);
  vi.mocked(listKbSyncState).mockResolvedValue({ items: [] } as never);
  mockTasks.mockImplementation(async (params: any = {}) => {
    let rows = ALL_TASKS;
    if (params.status === 'disabled') rows = rows.filter(r => !r.enabled);
    if (params.status === 'enabled') rows = rows.filter(r => r.enabled);
    if (params.task_type) rows = rows.filter(r => r.task_type === params.task_type);
    if (params.keyword) rows = rows.filter(r => r.name.includes(String(params.keyword)));
    return pageOf(rows, params, 'page_size');
  });
  mockRuns.mockImplementation(async (params: any = {}) => pageOf([], params, 'size'));
  mockSync.mockImplementation(async (params: any = {}) => {
    let rows = ALL_SYNC;
    if (params.status === 'inactive') rows = rows.filter(r => !r.is_active);
    if (params.status === 'active') rows = rows.filter(r => !!r.is_active);
    if (params.sync_mode) rows = rows.filter(r => r.sync_mode === params.sync_mode);
    if (params.keyword) rows = rows.filter(r => r.name.includes(String(params.keyword)));
    return pageOf(rows, params, 'page_size');
  });
});

afterEach(() => { vi.restoreAllMocks(); });

const renderPage = () => render(<MemoryRouter><TaskMonitor /></MemoryRouter>);

describe('任务监控 · 定时任务筛选与服务端分页', () => {
  it('首屏带 page/page_size 上送，总数来自服务端 total，前端只渲染当页', async () => {
    renderPage();

    expect(await screen.findByText('任务 25')).toBeInTheDocument();
    expect(lastTasks()).toMatchObject({ page: 1, page_size: 20 });
    // 「全部」哨兵不外传
    expect(lastTasks().status).toBeUndefined();
    expect(lastTasks().task_type).toBeUndefined();
    expect(lastTasks().source).toBeUndefined();
    // 25 条数据只渲染当页 20 条，总数仍显示服务端 total
    expect(screen.queryByText('任务 5')).not.toBeInTheDocument();
    expect(screen.getByText(/共\s*25\s*条/)).toBeInTheDocument();
  });

  it('翻页带新 page 重新请求并渲染对应页数据', async () => {
    renderPage();
    await screen.findByText('任务 25');

    await userEvent.click(screen.getByRole('button', { name: '下一页' }));

    expect(await screen.findByText('任务 5')).toBeInTheDocument();
    expect(screen.queryByText('任务 25')).not.toBeInTheDocument();
    expect(lastTasks()).toMatchObject({ page: 2, page_size: 20 });
  });

  it('改状态筛选把条件下推服务端并回第 1 页', async () => {
    renderPage();
    await screen.findByText('任务 25');
    await userEvent.click(screen.getByRole('button', { name: '下一页' }));
    await waitFor(() => expect(lastTasks().page).toBe(2));

    // 第 2 个下拉 = 状态；第 3 个选项 = 已停用
    await pickOption(1, 2);

    await waitFor(() => expect(lastTasks()).toMatchObject({ status: 'disabled', page: 1 }));
    // 总数来自服务端过滤后的全量（8 条停用），不是当页条数
    expect(await screen.findByText(/共\s*8\s*条/)).toBeInTheDocument();
  });

  it('改任务类型筛选把条件下推服务端并回第 1 页', async () => {
    renderPage();
    await screen.findByText('任务 25');

    // 第 3 个下拉 = 任务类型；第 5 个选项 = Agent 任务（当前数据无 agent，过滤后为空）
    await pickOption(2, 4);

    await waitFor(() => expect(lastTasks()).toMatchObject({ task_type: 'agent', page: 1 }));
    expect(lastTasks().page_size).toBe(20);
  });

  it('关键词搜索防抖后才提交，提交时回第 1 页', async () => {
    renderPage();
    await screen.findByText('任务 25');

    await userEvent.type(screen.getAllByRole('textbox')[0], '任务 1');
    // 停手前不逐字符打接口
    expect(lastTasks().keyword).toBeUndefined();

    await waitFor(() => expect(lastTasks().keyword).toBe('任务 1'), { timeout: 2000 });
    expect(lastTasks().page).toBe(1);
  });
});

describe('任务监控 · 队列任务关键词下推', () => {
  it('搜索框提交 keyword 到服务端', async () => {
    renderPage();
    await screen.findByText('任务 25');
    await userEvent.click(screen.getAllByRole('tab')[1]);

    await userEvent.type(screen.getAllByRole('textbox')[0], '日报');
    await waitFor(() => expect(lastRuns().keyword).toBe('日报'), { timeout: 2000 });
    expect(lastRuns()).toMatchObject({ page: 1, size: 20 });
  });
});

describe('任务监控 · 同步任务筛选与服务端分页', () => {
  it('状态筛选下推服务端并回第 1 页，总数来自服务端', async () => {
    renderPage();
    await screen.findByText('任务 25');
    await userEvent.click(screen.getAllByRole('tab')[2]);
    expect(await screen.findByText('同步 5')).toBeInTheDocument();
    expect(lastSync()).toMatchObject({ page: 1, page_size: 20 });
    expect(lastSync().status).toBeUndefined();
    expect(lastSync().sync_mode).toBeUndefined();

    // 同步页签第 1 个下拉 = 状态；第 3 个选项 = 已停用
    await pickOption(0, 2);

    await waitFor(() => expect(lastSync()).toMatchObject({ status: 'inactive', page: 1 }));
    // 5 条里 3 条已停用，总数必须来自服务端过滤后的全量
    expect(await screen.findByText(/共\s*3\s*条/)).toBeInTheDocument();
  });

  it('同步模式筛选下推服务端', async () => {
    renderPage();
    await screen.findByText('任务 25');
    await userEvent.click(screen.getAllByRole('tab')[2]);
    await screen.findByText('同步 5');

    // 第 2 个下拉 = 同步模式；第 2 个选项 = 全量
    await pickOption(1, 1);

    await waitFor(() => expect(lastSync()).toMatchObject({ sync_mode: 'full', page: 1 }));
  });
});

describe('任务监控 · 任务类型显示口径', () => {
  it('看板刷新任务显示为「看板刷新任务」，不落进「查询任务」；类型选项与显示同源', async () => {
    mockTasks.mockImplementation(async (params: any = {}) => pageOf([
      {
        ...task(1), kind: 'dashboard_refresh', task_type: 'dashboard_refresh', source: 'system',
        name: '看板刷新：示例看板', removable: false, ownership: 'system', owner_name: '系统',
      },
      {
        ...task(2), kind: 'system_job', task_type: 'system', source: 'system',
        name: '内置清理', removable: false, ownership: 'system', owner_name: '系统',
      },
    ], params, 'page_size'));

    renderPage();

    const dashRow = (await screen.findByText('看板刷新：示例看板')).closest('tr')!;
    expect(dashRow).toHaveTextContent('看板刷新任务');
    expect(dashRow).not.toHaveTextContent('查询任务');

    const jobRow = screen.getByText('内置清理').closest('tr')!;
    expect(jobRow).toHaveTextContent('系统任务');

    // 类型筛选选项必须与行内显示同一口径（两套判据漂移 = 用户以为筛不出来）
    await userEvent.click(screen.getAllByRole('combobox')[2]);
    const optionNames = (await screen.findAllByRole('option')).map(o => o.textContent);
    expect(optionNames).toEqual(['全部类型', '系统任务', '看板刷新任务', '查询任务', 'Agent 分析']);
  });
});

describe('任务监控 · 分页条固定可见（不随整页滚动）', () => {
  it('定时任务：表体是有界滚动口 + 表头吸顶，分页条在滚动口之外作尾根', async () => {
    renderPage();
    const table = (await screen.findByText('任务 25')).closest('table')!;

    expect(table.querySelector('thead')!.className).toContain('sticky');
    const scroller = table.closest('.overflow-auto');
    expect(scroller).not.toBeNull();
    // 分页条不得在滚动口内（否则会被滚走，用户得滚到底才看到「共 N 条 / 翻页」）
    expect(scroller!.querySelector('[data-slot="pagination-bar"]')).toBeNull();

    const bar = document.querySelector('[data-slot="pagination-bar"]')!;
    expect(bar.closest('.overflow-auto')).toBeNull();
    expect(bar.className).toContain('shrink-0');
  });

  it('同步任务：整段滚动，分页条 sticky 贴底保持可见', async () => {
    renderPage();
    await screen.findByText('任务 25');
    await userEvent.click(screen.getAllByRole('tab')[2]);
    await screen.findByText('同步 5');

    const bar = document.querySelector('[data-slot="pagination-bar"]')!;
    expect(bar.className).toContain('sticky');
    expect(bar.className).toContain('bottom-0');
    expect(bar.closest('.overflow-auto')).not.toBeNull();
  });
});
