import type { ComponentProps } from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import DashboardAutoRefresh, { type DashboardRefreshConfig } from '../DashboardAutoRefresh';
import { TooltipProvider } from '../ui/tooltip';
import client from '@/api/client';
import { toast } from '@/lib/toast';
import { useDashboardStore } from '@/stores/dashboardStore';

vi.mock('@/api/client', () => ({ default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn() } }));

const config: DashboardRefreshConfig = {
  dashboard_id: 10,
  schedule_type: 'interval',
  interval_seconds: 60,
  cron_expression: null,
  timezone: 'Asia/Shanghai',
  cache_ttl_seconds: 60,
  is_active: true,
  version: 1,
  last_run_at: null,
  last_status: null,
  run_count: 0,
};

const openMenu = () => fireEvent.keyDown(screen.getByRole('button', { name: '自动刷新与更多操作' }), { key: 'Enter' });
const renderControl = (props: Partial<ComponentProps<typeof DashboardAutoRefresh>> = {}) =>
  render(<TooltipProvider><DashboardAutoRefresh dashboardId={10} refreshManageable config={config} {...props} /></TooltipProvider>);

beforeEach(() => { vi.clearAllMocks(); });
afterEach(() => { cleanup(); useDashboardStore.getState().reset(); });

describe('服务端看板刷新控制', () => {
  it('无管理权限不渲染整板刷新，但保留更多操作菜单', () => {
    renderControl({ refreshManageable: false, menuItems: <div>大屏切板</div> });
    expect(screen.queryByRole('button', { name: '刷新数据' })).not.toBeInTheDocument();
    openMenu();
    expect(screen.getByText('大屏切板')).toBeInTheDocument();
  });

  it('固定周期移除 5/10 秒，包含 1/7/30 天与 Cron', () => {
    renderControl();
    openMenu();
    expect(screen.queryByText('每 5秒')).not.toBeInTheDocument();
    expect(screen.queryByText('每 10秒')).not.toBeInTheDocument();
    expect(screen.getByText('每 1天')).toBeInTheDocument();
    expect(screen.getByText('每 7天')).toBeInTheDocument();
    expect(screen.getByText('每 30天')).toBeInTheDocument();
    expect(screen.getByText('自定义 Cron')).toBeInTheDocument();
  });

  it('保存 Cron 周期时提交服务端配置接口', async () => {
    vi.mocked(client.put).mockResolvedValue({ data: { ...config, schedule_type: 'cron', cron_expression: '0 9 * * *', is_active: true } });
    renderControl();
    openMenu();
    fireEvent.change(screen.getByLabelText('刷新周期类型'), { target: { value: 'cron' } });
    fireEvent.change(screen.getByPlaceholderText('例如：*/5 * * * *'), { target: { value: '0 9 * * *' } });
    fireEvent.click(screen.getByRole('button', { name: '保存周期' }));
    await waitFor(() => expect(client.put).toHaveBeenCalledWith('/dashboard/10/refresh-config', expect.objectContaining({
      schedule_type: 'cron', cron_expression: '0 9 * * *', cache_ttl_seconds: 60,
    })));
  });

  it('TTL 命中只提示缓存，不轮询任务', async () => {
    vi.mocked(client.post).mockResolvedValue({ data: { run_id: null, status: 'cache_hit', cache_hit: true } });
    renderControl();
    fireEvent.click(screen.getByRole('button', { name: '刷新数据' }));
    await waitFor(() => expect(client.post).toHaveBeenCalledWith('/dashboard/10/refresh'));
    expect(client.get).not.toHaveBeenCalled();
  });

  it('手动刷新按 run_id 轮询，成功后回读看板缓存', async () => {
    vi.mocked(client.post).mockResolvedValue({ data: { run_id: 1, status: 'queued' } });
    vi.mocked(client.get).mockResolvedValue({ data: { run_id: 1, status: 'success' } });
    const onCompleted = vi.fn();
    renderControl({ onCompleted });
    fireEvent.click(screen.getByRole('button', { name: '刷新数据' }));
    await waitFor(() => expect(client.get).toHaveBeenCalledWith('/dashboard/10/refresh-runs/1'));
    await waitFor(() => expect(onCompleted).toHaveBeenCalledTimes(1));
  });

  it('刷新进行中把已完成的图先落到覆盖层（渐进式，不等整板跑完）', async () => {
    // 看板已登记：覆盖层只接受本板图表（防串板）
    useDashboardStore.setState({ dashboards: [{ id: 10, name: '板', charts: [{ id: 3 }, { id: 4 }] }] as any, currentId: 10 });
    vi.mocked(client.post).mockResolvedValue({ data: { run_id: 7, status: 'queued' } });
    vi.mocked(client.get).mockImplementation(((url: string) => {
      if (url === '/dashboard/10/refresh-runs/7/charts') {
        return Promise.resolve({ data: { run_id: 7, status: 'running', charts: [
          { id: 3, data_cache: '{"columns":["a"],"rows":[[1]]}', data_cache_at: '2026-12-07T06:21:03' },
        ] } });
      }
      // run 一直在跑：图面必须已能拿到已完成的那张，而不是等终态才一次蹦出
      return Promise.resolve({ data: { run_id: 7, status: 'running' } });
    }) as any);

    renderControl();
    fireEvent.click(screen.getByRole('button', { name: '刷新数据' }));
    await waitFor(() => expect(client.get).toHaveBeenCalledWith(
      '/dashboard/10/refresh-runs/7/charts', expect.anything()));
    await waitFor(() => expect(useDashboardStore.getState().chartCache[3]).toBeTruthy());
    expect(JSON.parse(useDashboardStore.getState().chartCache[3]).rows).toEqual([[1]]);
    // 只回本板图表：同板未完成的 4 不得被凭空填充
    expect(useDashboardStore.getState().chartCache[4]).toBeUndefined();
  });

  it('逐图进度拉取失败必须可见（每个 run 只提示一次），且不改变整板刷新的终态结论', async () => {
    // 缺陷回归锁：曾把这里的失败 catch 掉静默不报，端点 500 时用户只看到“还是一起蹦出来”
    const errorSpy = vi.spyOn(toast, 'error').mockReturnValue(1 as any);
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const onCompleted = vi.fn();
    vi.mocked(client.post).mockResolvedValue({ data: { run_id: 5, status: 'queued' } });
    let runPolls = 0;
    vi.mocked(client.get).mockImplementation(((url: string) => {
      if (url.endsWith('/charts')) return Promise.reject({ response: { status: 500 }, message: 'Request failed' });
      runPolls += 1;
      return Promise.resolve({ data: { run_id: 5, status: runPolls >= 3 ? 'success' : 'running' } });
    }) as any);

    renderControl({ onCompleted });
    fireEvent.click(screen.getByRole('button', { name: '刷新数据' }));
    // 轮询间隔 1s、连跑 3 轮才到终态，默认 1s 的 waitFor 必然超时，这里放宽到 5s
    await waitFor(() => expect(onCompleted).toHaveBeenCalledTimes(1), { timeout: 5000 });
    // 多轮轮询都失败也只提示一次，带上可诊断原因
    expect(errorSpy).toHaveBeenCalledTimes(1);
    expect(String(errorSpy.mock.calls[0][0])).toContain('HTTP 500');
    expect(warnSpy).toHaveBeenCalled();
    errorSpy.mockRestore(); warnSpy.mockRestore();
  });

  it('刷新进行中置位整板刷新状态（图表按钮据此转动），终态后清除', async () => {
    vi.mocked(client.post).mockResolvedValue({ data: { run_id: 1, status: 'queued' } });
    // 任务未到终态前不回包：模拟服务端异步跑，期间图面必须显示在刷新
    let resolveRun!: (value: any) => void;
    vi.mocked(client.get).mockReturnValue(new Promise(resolve => { resolveRun = resolve; }) as any);
    renderControl();
    fireEvent.click(screen.getByRole('button', { name: '刷新数据' }));
    await waitFor(() => expect(useDashboardStore.getState().refreshingBoardIds.has(10)).toBe(true));
    resolveRun({ data: { run_id: 1, status: 'success' } });
    await waitFor(() => expect(useDashboardStore.getState().refreshingBoardIds.has(10)).toBe(false));
  });
});
