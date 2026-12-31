import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import EmbedPage from '../EmbedPage';
import client, { setAuthSession } from '@/api/client';
import { EMBED_MSG_SOURCE } from '@/lib/embedSession';
import { useDashboardStore } from '@/stores/dashboardStore';
import { useThemeStore } from '@/stores/themeStore';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn() },
  setAuthSession: vi.fn(),
}));

vi.mock('@/hooks/useVisLibrary', () => ({
  useVisLibrary: () => ({ items: [], loading: false, error: null, loaded: true, refresh: vi.fn() }),
}));

vi.mock('@/components/DashboardCanvas', () => ({
  ResponsiveDashboardCanvas: ({ variant }: any) => <div data-testid="mock-canvas" data-variant={variant} />,
}));

vi.mock('@/components/DashboardParams', () => ({
  DashboardRuntimeParams: ({ onParamsChange }: any) => (
    <button type="button" data-testid="mock-params-change" onClick={() => onParamsChange({ region: '华东' })}>改参</button>
  ),
}));

const BOARD = {
  id: 42,
  name: '经营总览（嵌入）',
  description: '集团运营核心指标',
  status: 'published',
  workspace_id: 5,
  filters: { pageHeader: { subtitle: 'Executive 副标题' } },
  params: [{ name: 'region', default: '全部' }],
  page_params: [],
  charts: [],
  updated_at: '2026-12-30T10:00:00',
  data_updated_at: '2026-12-30T10:05:00',
};

function lastHostMsg(postSpy: ReturnType<typeof vi.spyOn>, type: string) {
  const calls = postSpy.mock.calls.filter((c: any[]) => (c[0] as any)?.type === type && (c[0] as any)?.source === EMBED_MSG_SOURCE);
  return calls[calls.length - 1];
}

describe('EmbedPage 独立嵌入数据页', () => {
  const realGet = client.get;
  let postSpy: ReturnType<typeof vi.spyOn>;
  let refreshSpy: ReturnType<typeof vi.spyOn>;
  const originalLocation = window.location;

  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    window.history.replaceState({}, '', '/embed/view/42');
    vi.mocked(setAuthSession).mockImplementation(() => {});
    refreshSpy = vi.spyOn(useDashboardStore.getState(), 'refreshCharts').mockResolvedValue(true as any);
    vi.spyOn(useDashboardStore.getState(), 'cancelChartRefresh').mockImplementation(() => {});
    postSpy = vi.spyOn(window.parent, 'postMessage').mockImplementation(() => {});
    vi.mocked(client.get).mockImplementation(async (url: string) => {
      if (url === '/embed/dashboards/42') return { data: { ...BOARD } } as any;
      if (url === '/embed/dashboards') return { data: { items: [{ id: 42, name: BOARD.name }] } } as any;
      throw new Error(`unexpected GET ${url}`);
    });
    useDashboardStore.setState({ dashboards: [], currentId: null, paramValues: {}, pageParamValues: {}, pageParams: [] } as any);
  });

  afterEach(() => {
    cleanup();
    client.get = realGet;
    vi.restoreAllMocks();
    Object.defineProperty(window, 'location', { configurable: true, value: originalLocation });
  });

  it('hash token 同步抹除地址栏、只存内存、渲染无外壳数据页并通知宿主 ready', async () => {
    window.history.replaceState({}, '', '/embed/view/42?header=0&params=%7B%22region%22%3A%22%E5%8D%8E%E5%8D%97%22%7D#token=at-secret&rt=rt-secret');
    const { unmount } = render(<EmbedPage />);

    // 地址栏同步不再含 token（不等异步接口返回）
    expect(window.location.hash).toBe('');
    expect(window.location.href).not.toContain('at-secret');

    expect(await screen.findByTestId('embed-page')).toBeInTheDocument();
    expect(screen.queryByTestId('embed-header')).not.toBeInTheDocument(); // ?header=0
    expect(screen.getByTestId('mock-canvas').dataset.variant).toBe('embed');
    expect(useDashboardStore.getState().paramValues.region).toBe('华南');
    expect(client.get).toHaveBeenCalledWith('/embed/dashboards/42', expect.anything());
    expect(lastHostMsg(postSpy, 'ready')).toBeTruthy();
    expect((lastHostMsg(postSpy, 'ready') as any)[0].dashboardId).toBe(42);
    expect((lastHostMsg(postSpy, 'ready') as any)[1]).not.toBe('*');
    // token 绝不落 localStorage
    expect(localStorage.getItem('token')).toBeNull();
    expect(JSON.stringify(localStorage)).not.toContain('at-secret');

    unmount();
    expect(setAuthSession).toHaveBeenLastCalledWith(null);
  });

  it('渲染页头名称/副标题/更新时间，筛选栏 onParamsChange 同步 URL 并发 paramsChange', async () => {
    window.history.replaceState({}, '', '/embed/view/42#token=at-1&rt=rt-1');
    render(<EmbedPage />);
    expect(await screen.findByTestId('embed-header')).toHaveTextContent('经营总览（嵌入）');
    expect(screen.getByTestId('embed-header')).toHaveTextContent('Executive 副标题');
    expect(screen.getByTestId('embed-header-updated-at')).toHaveTextContent('数据更新时间');

    screen.getByTestId('mock-params-change').click();
    const ev = lastHostMsg(postSpy, 'paramsChange');
    expect(ev).toBeTruthy();
    expect((ev as any)[0].values).toEqual({ region: '华东' });
    expect(decodeURIComponent(window.location.search)).toContain('华东');
  });

  it('无 token 时显式报错并发 error（不跳 /login）；宿主 setToken 后恢复加载', async () => {
    window.history.replaceState({}, '', '/embed/view/42');
    render(<EmbedPage />);

    expect(await screen.findByTestId('embed-error-page')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('缺少嵌入访问令牌');
    expect(lastHostMsg(postSpy, 'error')).toBeTruthy();
    expect(window.location.pathname).toBe('/embed/view/42');

    window.dispatchEvent(new MessageEvent('message', {
      origin: window.location.origin,
      source: window,
      data: { type: 'setToken', token: 'host-at-1', refreshToken: 'host-rt-1' },
    }));
    expect(await screen.findByTestId('embed-page')).toBeInTheDocument();
  });

  it('入站 setParams/refresh/setTheme 响应合法来源并拒绝跨源与自身回声；setParams 不回发 paramsChange', async () => {
    window.history.replaceState({}, '', '/embed/view/42#token=at-1&rt=rt-1');
    render(<EmbedPage />);
    await screen.findByTestId('embed-page');
    refreshSpy.mockClear();
    postSpy.mockClear();

    // 跨源伪造消息被忽略
    window.dispatchEvent(new MessageEvent('message', {
      origin: 'https://evil.example', source: window, data: { type: 'refresh' },
    }));
    expect(refreshSpy).not.toHaveBeenCalled();

    // 自身回声被忽略
    window.dispatchEvent(new MessageEvent('message', {
      origin: window.location.origin, source: window,
      data: { source: EMBED_MSG_SOURCE, type: 'refresh' },
    }));
    expect(refreshSpy).not.toHaveBeenCalled();

    // 合法来源 setParams：更新 store + 触发刷新 + 不回发 paramsChange（防回声循环）
    window.dispatchEvent(new MessageEvent('message', {
      origin: window.location.origin, source: window,
      data: { type: 'setParams', values: { region: '华北' } },
    }));
    await waitFor(() => expect(useDashboardStore.getState().paramValues.region).toBe('华北'));
    expect(refreshSpy).toHaveBeenCalledWith(42);
    expect(lastHostMsg(postSpy, 'paramsChange')).toBeUndefined();

    // refresh
    window.dispatchEvent(new MessageEvent('message', {
      origin: window.location.origin, source: window, data: { type: 'embed:refresh' },
    }));
    expect(refreshSpy).toHaveBeenCalledTimes(2);

    // setTheme：内存覆盖，不污染 localStorage 主题偏好
    window.dispatchEvent(new MessageEvent('message', {
      origin: window.location.origin, source: window, data: { type: 'setTheme', theme: 'dark' },
    }));
    await waitFor(() => expect(useThemeStore.getState().surfaceOverride).toBe('dark'));
    const persistedTheme = JSON.parse(localStorage.getItem('chatbi-theme') || '{}');
    expect(persistedTheme.state?.theme).toBe('light');
    expect(persistedTheme.state?.surfaceOverride).toBeUndefined();
  });

  it('401 会话刷新失败触发 onAuthFailure → 显示过期错误页并发 auth_expired（不跳登录）', async () => {
    let capturedSession: any = null;
    vi.mocked(setAuthSession).mockImplementation((s: any) => { if (s) capturedSession = s; });
    window.history.replaceState({}, '', '/embed/view/42#token=at-1&rt=rt-1');
    render(<EmbedPage />);
    await screen.findByTestId('embed-page');
    expect(capturedSession).toBeTruthy();

    capturedSession.onAuthFailure('token_expired');
    expect(await screen.findByTestId('embed-error-page')).toBeInTheDocument();
    expect(lastHostMsg(postSpy, 'auth_expired')).toBeTruthy();
    expect(window.location.pathname).toBe('/embed/view/42');
  });

  it('看板未授权 403（dashboard_not_allowed）显式报「无权访问该看板」并可重试', async () => {
    vi.mocked(client.get).mockRejectedValueOnce({ response: { status: 403, data: { code: 'dashboard_not_allowed', detail: '该应用未被授权嵌入此看板' } } });
    window.history.replaceState({}, '', '/embed/view/42#token=at-1');
    render(<EmbedPage />);
    expect(await screen.findByTestId('embed-error-page')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('无权访问该看板');
    expect(screen.getByTestId('embed-error-detail')).toHaveTextContent('该应用未被授权嵌入此看板');
  });
});
