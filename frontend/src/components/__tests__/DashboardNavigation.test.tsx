import fs from 'node:fs';
import path from 'node:path';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { WorkspaceBoundary, WorkspaceEntry } from '../WorkspaceRoute';
import SectionSwitcher from '../SectionSwitcher';
import Analysis from '@/pages/Analysis';
import Screen from '@/pages/Screen';
import DashboardPage from '@/pages/Dashboard';
import WorkspaceDashboards from '@/pages/WorkspaceDashboards';
import WorkspaceDashboardGroup from '@/pages/WorkspaceDashboardGroup';
import WorkspaceLayout from '../WorkspaceLayout';
import { TooltipProvider } from '../ui/tooltip';
import { useWorkspaceStore, type Workspace } from '@/stores/workspaceStore';
import { useDashboardStore, type Dashboard } from '@/stores/dashboardStore';
import { useAuthStore } from '@/stores/authStore';
import { usePermissionStore } from '@/stores/permissionStore';
import { useChatStore } from '@/stores/chatStore';
import { invalidateCatalogCache } from '@/lib/dashboardCatalog';
import { THUMB_FRAME_H } from '@/components/DashboardThumbnailFrame';
import client from '@/api/client';

vi.mock('@/api/client', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('@/hooks/useVisLibrary', () => ({ useVisLibrary: () => ({ items: [], error: '', refresh: vi.fn() }) }));
vi.mock('@/components/DashboardCanvas', () => ({ ResponsiveDashboardCanvas: () => <div>响应式网格</div>, FittedDashboardCanvas: () => <div>大屏画布</div>, DashboardThumbnail: () => null, ChartGlyph: () => <div>缩影</div> }));
vi.mock('@/components/DashboardParams', () => ({ DashboardRuntimeParams: () => null }));
const ws = (id = 7) => ({ id, name: `空间 ${id}`, user_default: true } as Workspace);
const board = (id: number, status: Dashboard['status'] = 'enabled', is_default = false): Dashboard => ({ id, name: `看板 ${id}`, status, is_default, charts: [], filters: {}, description: '', layout: [], params: [], page_params: [], owner_id: 1, is_public: false, carousel_interval: 10, sort_order: id, created_at: '', updated_at: '' });
// 组目录行(轻量) + 卡片清单展示字段(描述/图表数/几何预览/editable); 未分组兑底组
// editable=false 模拟「角色授予可见」的看板: 能看, 不能编辑
const groupBoard = (id: number, status: Dashboard['status'] = 'enabled', is_default = false) => ({
  id, name: `看板 ${id}`, status, is_default, sort_order: id, description: `看板 ${id} 的口径说明`, chart_count: 2,
  editable: id !== 4, owner_id: id === 4 ? 1 : 9,
  updated_at: '2026-10-01T08:00:00', preview: { width: 1920, height: 1080, charts: [{ id: 11, chart_type: 'bar', position: { x: 40, y: 40, w: 600, h: 400 } }] },
});
// 组内数组顺序 = 管理端「组合内看板」的编排顺序（服务端按 adh_dashboard_group_items.sort 下发）。
// 故意把「默认看板」(看板 3) 排在第 2 位：锁定“编排首位说了算、is_default 不再抢位”，
// 同时 sort 取上移/下移写入的真实值（(i+1)*10）而不是清一色 0。
const groupsFixture = () => ([
  { id: 7, name: '经营组', description: '', sort: 10, dashboards: [groupBoard(1, 'closed'), groupBoard(2), groupBoard(3, 'enabled', true)] },
  { id: 0, name: '未分组', description: '', sort: 9999, dashboards: [groupBoard(4)] },
]);
function Path() { const location = useLocation(); return <output data-testid="path">{location.pathname}{location.search}</output>; }
// 数据看板已收进工作空间: 一级 = /ws/:ws/dashboards(组合卡片清单), 组合入口 = …/dashboards/group/:groupId(直接跳看板详情),
// 详情 = /ws/:ws/dashboards/:id; 旧独立看板域(/dashboards*)只保留重定向。
function routes(path: string) {
  return render(<TooltipProvider><MemoryRouter initialEntries={[path]}><Path /><Routes>
    <Route path="/" element={<WorkspaceEntry module="workspace" />} /><Route path="/page/:dashboardId" element={<WorkspaceEntry legacyId />} />
    <Route path="/dashboards" element={<WorkspaceEntry module="dashboards" />} />
    <Route path="/dashboards/:groupId" element={<WorkspaceEntry module="dashboards" />} />
    <Route path="/dashboards/:groupId/:dashboardId" element={<WorkspaceEntry module="dashboards" legacyId />} />
    <Route path="/ws/:workspaceId/dashboards" element={<WorkspaceDashboards />} />
    <Route path="/ws/:workspaceId/dashboards/group/:groupId" element={<WorkspaceDashboardGroup />} />
    <Route path="/ws/:workspaceId/dashboards/:dashboardId" element={<Analysis />} />
    <Route path="/screen/:dashboardId" element={<Screen />} />
    <Route path="/system/dashboards" element={<DashboardPage />} />
    <Route path="/system/dashboards/:dashboardId" element={<Analysis />} />
  </Routes></MemoryRouter></TooltipProvider>);
}
beforeEach(() => {
  vi.clearAllMocks(); localStorage.clear();
  invalidateCatalogCache();  // 目录 30s 内存缓存: 用例之间不得串数据
  useWorkspaceStore.getState().reset(); useDashboardStore.getState().reset(); useChatStore.getState().reset();
  useWorkspaceStore.setState({ loaded: true, workspaces: [ws(7)], currentWorkspaceId: 7 });
  // 菜单/模块入口仅在权限就绪后渲染(未就绪时是骨架)，默认按“不限制”角色预置
  usePermissionStore.setState({ loaded: true, unrestricted: true, perms: null, allowedMenus: null });
  vi.mocked(client.get).mockImplementation(async url => {
    if (url === '/dashboard/groups/visible') return { data: groupsFixture() };
    if (url === '/dashboard/groups') return { data: [] };
    if (url.startsWith('/dashboard/tags')) return { data: ['经营'] };   // 标签候选：服务端可见域并集
    const m = /^\/dashboard\/(\d+)$/.exec(url);
    if (m) return { data: board(Number(m[1])) };
    const boards = [board(1, 'closed', true), board(2), board(3, 'enabled', true)];
    // 看板管理页走服务端真分页（带 page_size 回信封），编辑器/下钻选择器仍拿全量裸数组
    if (url.includes('page_size=')) return { data: { items: boards, total: boards.length, page: 1, page_size: 20 } };
    return { data: boards };
  });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); useAuthStore.setState({ user: null }); usePermissionStore.setState({ loaded: false, unrestricted: true, perms: null, allowedMenus: null }); });

describe('工作空间数据看板 — 组合卡片清单', () => {
  it('一级列组合卡：卡高固定不随看板内容撑大，可看数/未启用数显式提示', async () => {
    routes('/ws/7/dashboards');
    const card = (await screen.findByRole('button', { name: '进入组合 经营组' })).closest('article')!;
    // 缩略图槽固定高度 + 裁切：以前按看板画布比例撑高，长画布能顶到一屏多
    // 高度只断言共享常量 THUMB_FRAME_H（工作区与看板管理同一口径），不写字面量：
    // 写死高度会让“改一处两边同步”的护栏变成误报（框高从 h-40 收到 h-24 时本用例曾误红）
    const frame = card.querySelector(`.${THUMB_FRAME_H}`)!;
    expect(frame.className).toContain('overflow-hidden');
    expect(within(card).getByText('2 个可看看板')).toBeInTheDocument();
    expect(within(card).getByText('1 个未启用')).toBeInTheDocument();
    // 「未分组」不再算一个组合：只剩 1 个真组合（经营组），看板总数含未分组
    expect(screen.getByText('1 个组合 · 3 个看板')).toBeInTheDocument();
    // 真组合内的看板不铺平（经营组里的看板 3 仍收在组合卡内），也不留一排过滤按钮
    expect(screen.queryByRole('button', { name: '打开看板 看板 3' })).not.toBeInTheDocument();
    expect(screen.queryByRole('group', { name: '按看板组合筛选' })).not.toBeInTheDocument();
    // 未分组看板平铺为单看板卡，不再包在一张「未分组」组合卡里
    expect(screen.queryByRole('button', { name: '进入组合 未分组' })).not.toBeInTheDocument();
    expect(await screen.findByRole('button', { name: '打开看板 看板 4' })).toBeInTheDocument();
    expect(within(card).getByRole('button', { name: '看板 2' })).toBeInTheDocument();
    expect(within(card).getByRole('button', { name: '大屏轮播 经营组' })).toBeInTheDocument();
  });
  it('组合卡与组内快捷项严格跟随服务端目录顺序（前端不按 id/名称二次重排）', async () => {
    vi.mocked(client.get).mockImplementation(async url => {
      if (url === '/dashboard/groups/visible') return { data: [
        // 目录已按管理端 sort 出序: 后建的 8 组排在 7 组前, 组内 3 号板排在 2 号前
        { id: 8, name: 'B 组合', description: '', sort: 10, dashboards: [groupBoard(3), groupBoard(2)] },
        { id: 7, name: 'A 组合', description: '', sort: 20, dashboards: [groupBoard(1)] },
        { id: 0, name: '未分组', description: '', sort: 9999, dashboards: [] },
      ] };
      const m = /^\/dashboard\/(\d+)$/.exec(url);
      if (m) return { data: board(Number(m[1])) };
      return { data: [] };
    });
    routes('/ws/7/dashboards');
    await screen.findByRole('button', { name: '进入组合 B 组合' });
    expect(screen.getAllByRole('button', { name: /^进入组合/ }).map(b => b.getAttribute('aria-label')))
      .toEqual(['进入组合 B 组合', '进入组合 A 组合']);
    const card = screen.getByRole('button', { name: '进入组合 B 组合' }).closest('article')!;
    expect(within(card).getAllByRole('button').map(b => b.textContent).filter(t => t === '看板 3' || t === '看板 2'))
      .toEqual(['看板 3', '看板 2']);
  });
  it('点组合卡直接进入编排首位看板（「默认」不再抢位），不再中间插一层看板卡', async () => {
    routes('/ws/7/dashboards');
    fireEvent.click(await screen.findByRole('button', { name: '进入组合 经营组' }));
    // 看板 1 未启用被跳过, 看板 3 虽是默认但排第 2 位 → 入口是编排首位的看板 2
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/2'));
    await screen.findByText('响应式网格');
  });
  it('组合卡轮播起点与“进入看板”是同一块屏（同为编排首位），并携带 group', async () => {
    routes('/ws/7/dashboards');
    fireEvent.click(await screen.findByRole('button', { name: '大屏轮播 经营组' }));
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/screen/2?group=7&from='));
  });
  it('组合卡内的看板快捷项直达对应看板详情', async () => {
    routes('/ws/7/dashboards');
    const card = (await screen.findByRole('button', { name: '进入组合 经营组' })).closest('article')!;
    fireEvent.click(within(card).getByRole('button', { name: '看板 2' }));
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/2'));
  });
  it('搜索跨组合直接找看板，命中项标出所属组合', async () => {
    routes('/ws/7/dashboards');
    await screen.findByRole('button', { name: '进入组合 经营组' });
    fireEvent.change(screen.getByLabelText('搜索看板'), { target: { value: '看板 4' } });
    const card = (await screen.findByRole('button', { name: '打开看板 看板 4' })).closest('article')!;
    expect(within(card).getByText('未分组')).toBeInTheDocument();
    expect(screen.getByText('1 个匹配看板')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^进入组合/ })).not.toBeInTheDocument();
  });
  it('清单加载失败显式报错，重试后恢复', async () => {
    vi.mocked(client.get).mockRejectedValueOnce(new Error('offline'));
    routes('/ws/7/dashboards');
    expect(await screen.findByText('加载看板清单失败，请重试')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByRole('button', { name: '进入组合 经营组' })).toBeInTheDocument();
  });
  it('角色无可见看板时清单给出空态引导(fail-closed 不伪造内容)', async () => {
    vi.mocked(client.get).mockImplementation(async url => (url === '/dashboard/groups/visible' ? { data: [] } : { data: [] }));
    routes('/ws/7/dashboards');
    expect(await screen.findByText('还没有分配给你的看板')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^进入组合/ })).not.toBeInTheDocument();
  });
  it('目录 30s 缓存：清单→详情复用同一份目录，失效后回源', async () => {
    const groupCalls = () => vi.mocked(client.get).mock.calls.filter(([u]) => u === '/dashboard/groups/visible').length;
    const view = routes('/ws/7/dashboards');
    await screen.findByRole('button', { name: '进入组合 经营组' });
    expect(groupCalls()).toBe(1);
    fireEvent.click(screen.getByRole('button', { name: '进入组合 经营组' }));
    await screen.findByText('响应式网格');
    expect(groupCalls()).toBe(1);  // 详情页复用缓存, 不重复拉整份目录
    view.unmount();
    invalidateCatalogCache();       // 看板/图表/分组写操作后的失效路径
    routes('/ws/7/dashboards');
    await screen.findByRole('button', { name: '进入组合 经营组' });
    expect(groupCalls()).toBe(2);  // 失效后回源
  });
  it('旧独立看板链接重定向到工作空间看板清单/详情', async () => {
    routes('/dashboards');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards'));
  });
  it('旧看板深链重定向保留看板 id', async () => {
    routes('/dashboards/7/3');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/3'));
  });
  it('进入工作空间默认落智能问数（不再是看板清单）', async () => {
    render(<TooltipProvider><MemoryRouter initialEntries={['/home']}><Path /><Routes>
      <Route path="/home" element={<SectionSwitcher current="home" />} />
      <Route path="/ws/:workspaceId/dashboards" element={<WorkspaceDashboards />} />
      <Route path="/ws/:workspaceId/chat" element={<div>智能问数主体</div>} />
    </Routes></MemoryRouter></TooltipProvider>);
    fireEvent.keyDown(screen.getByRole('button', { name: '切换模块' }), { key: 'Enter' });
    fireEvent.click(await screen.findByRole('menuitem', { name: /工作空间/ }));
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/chat'));
    expect(screen.getByText('智能问数主体')).toBeInTheDocument();
  });
  it('工作空间入口(/workspace)重定向到默认页智能问数', async () => {
    render(<TooltipProvider><MemoryRouter initialEntries={['/workspace']}><Path /><Routes>
      <Route path="/workspace" element={<WorkspaceEntry module="workspace" />} />
      <Route path="/ws/:workspaceId/dashboards" element={<WorkspaceDashboards />} />
      <Route path="/ws/:workspaceId/chat" element={<div>智能问数主体</div>} />
    </Routes></MemoryRouter></TooltipProvider>);
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/chat'));
  });
  it('旧看板域书签仍落看板清单（链接语义不随默认页移动）', async () => {
    render(<TooltipProvider><MemoryRouter initialEntries={['/dashboards']}><Path /><Routes>
      <Route path="/dashboards" element={<WorkspaceEntry module="dashboards" />} />
      <Route path="/ws/:workspaceId/dashboards" element={<WorkspaceDashboards />} />
      <Route path="/ws/:workspaceId/chat" element={<div>智能问数主体</div>} />
    </Routes></MemoryRouter></TooltipProvider>);
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards'));
    expect(screen.queryByText('智能问数主体')).not.toBeInTheDocument();
  });
});

describe('组合入口路由 — 直接跳看板详情', () => {
  it('/ws/7/dashboards/group/7 重定向到组内编排首位看板', async () => {
    routes('/ws/7/dashboards/group/7');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/2'));
    await screen.findByText('响应式网格');
  });
  it('未分组（id=0）能正常进入，不被当成缺失', async () => {
    routes('/ws/7/dashboards/group/0');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/4'));
  });
  it('未知/已被收回的组合显式报错并给返回出口，不拿别的组内容充数', async () => {
    routes('/ws/7/dashboards/group/99');
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('这个组合不存在，或你已无权查看');
    expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/group/99');
    fireEvent.click(within(alert).getByRole('button', { name: '返回组合清单' }));
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards'));
  });
  it('组内只有未启用看板时说明原因，不静默跳到别的看板', async () => {
    vi.mocked(client.get).mockImplementation(async url => (url === '/dashboard/groups/visible'
      ? { data: [{ id: 5, name: '试运行组', description: '', sort: 0, dashboards: [groupBoard(1, 'closed')] }] } as any
      : { data: [] }));
    routes('/ws/7/dashboards/group/5');
    expect(await screen.findByRole('alert')).toHaveTextContent('组合「试运行组」里还没有可看的看板');
    expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/group/5');
  });
  it('旧组合链接 /dashboards/<groupId> 最终落到该组合的编排首位看板', async () => {
    routes('/dashboards/7');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/2'));
  });
});

describe('工作空间数据看板 — 详情与仪表盘组维度', () => {
  it('深链看板归位所在组（跨组可解析）', async () => {
    routes('/ws/7/dashboards/2');
    expect(await screen.findByText('响应式网格')).toBeInTheDocument();
  });
  it('详情返回落点为看板清单', async () => {
    routes('/ws/7/dashboards/2');
    await screen.findByText('响应式网格');
    fireEvent.click(screen.getByRole('button', { name: '返回看板清单' }));
    expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards');
  });
  it('页头只有一行：切换条即标题，组下拉与工具条同排', async () => {
    const { container } = routes('/ws/7/dashboards/2');
    await screen.findByText('响应式网格');
    expect(container.querySelectorAll('header')).toHaveLength(1);
    const header = container.querySelector('header')!;
    // 标题不再与选中的 pill 重复一份：h1 收进 sr-only，可见文字由切换条承载
    expect(header.querySelector('h1')?.className).toContain('sr-only');
    expect(within(header).getByRole('navigation', { name: '同组看板' })).toBeInTheDocument();
    expect(within(header).getByRole('button', { name: '切换仪表盘组' })).toBeInTheDocument();
    expect(within(header).getByRole('toolbar', { name: '看板操作' })).toBeInTheDocument();
    expect(document.querySelectorAll('nav[aria-label="同组看板"]')).toHaveLength(1);
  });
  it('看板详情页不放 AS-BOT 入口（阅读页不给第二个对话入口）', async () => {
    routes('/ws/7/dashboards/2');
    await screen.findByText('响应式网格');
    // 入口与面板都不挂：只去掉按钮、留着面板，其他页打开的会话态还会突兄出现
    expect(screen.queryByLabelText('智能助手')).toBeNull();
    expect(screen.queryByText('智能助手')).toBeNull();
    // 工具栏只剩刷新/播放/全屏，右端不再有圆形助手徽标
    const header = document.querySelector('header')!;
    expect(within(header).getByRole('toolbar', { name: '看板操作' })).toBeInTheDocument();
    expect(header.querySelectorAll('[aria-label="智能助手"]')).toHaveLength(0);
  });

  it('切换同组看板不整页重载：保留页头与内容，只显进度条', async () => {
    let release: () => void = () => {};
    vi.mocked(client.get).mockImplementation(async (url: string) => {
      if (url === '/dashboard/groups/visible') return { data: groupsFixture() } as any;
      const m = /^\/dashboard\/(\d+)$/.exec(url);
      if (m) {
        // 看板 2 的详情故意挂住，用来观察切换瞬间的页面形态
        if (Number(m[1]) === 2) await new Promise<void>(r => { release = r; });
        return { data: board(Number(m[1])) } as any;
      }
      return { data: [] } as any;
    });
    routes('/ws/7/dashboards/3');
    await screen.findByText('响应式网格');
    fireEvent.click(screen.getByRole('button', { name: '看板 2' }));
    await screen.findByRole('progressbar', { name: '正在加载看板' });
    // 关键：不能把整页换成一句“正在加载看板…”，页头与上一份内容必须还在
    expect(screen.queryByText('正在加载看板…')).toBeNull();
    expect(screen.getByRole('navigation', { name: '同组看板' })).toBeInTheDocument();
    expect(screen.getByText('响应式网格')).toBeInTheDocument();
    act(() => release());
    await waitFor(() => expect(screen.queryByRole('progressbar')).toBeNull());
  });
  it('工作空间看板页不再提供「看板目录」抽屉', async () => {
    // 产品决策 2026-10-27：侧栏清单 + 页头切换条 + 组合下拉已覆盖跳转，抽屉重复且多占一个页头图标位。
    routes('/ws/7/dashboards/2'); await screen.findByText('响应式网格');
    expect(screen.queryByRole('button', { name: '打开看板目录' })).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    // 组内可见项的切换职责由分段控件承担（当前组 ∩ 角色可见的已启用项，未启用项不混进）
    const tabs = screen.getByRole('navigation', { name: '同组看板' });
    expect(within(tabs).getByRole('button', { name: '看板 2' })).toBeInTheDocument();
    expect(within(tabs).getByRole('button', { name: '看板 3' })).toBeInTheDocument();
    expect(within(tabs).queryByRole('button', { name: '看板 1' })).not.toBeInTheDocument();
    // 点切换条仍能跳转对应看板
    fireEvent.click(within(tabs).getByRole('button', { name: '看板 3' }));
    expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/3');
  });
  it('组加载失败显示重试，重试后恢复渲染', async () => {
    vi.mocked(client.get).mockRejectedValueOnce(new Error('offline'));
    routes('/ws/7/dashboards/2');
    expect(await screen.findByText('加载仪表盘组失败')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByText('响应式网格')).toBeInTheDocument();
  });
  it('可见集 fail-closed：角色无授权看板时不渲染内容', async () => {
    vi.mocked(client.get).mockImplementation(async url => {
      if (url === '/dashboard/groups/visible') return { data: [{ id: 0, name: '未分组', description: '', sort: 9999, dashboards: [] }] };
      return { data: [] };
    });
    routes('/ws/7/dashboards/2');
    expect(await screen.findByText('看板不存在或无访问权限')).toBeInTheDocument();
    expect(screen.queryByText('响应式网格')).not.toBeInTheDocument();
  });
  it('跨空间请求竞态只保留最后响应，退出账号清理并拒绝迟到响应', async () => {
    let resolveOld!: (value: any) => void;
    vi.mocked(client.get).mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve; })).mockResolvedValueOnce({ data: [board(8)] });
    const old = useDashboardStore.getState().loadDashboards(7);
    await useDashboardStore.getState().loadDashboards(8);
    resolveOld({ data: [board(7)] }); await old;
    expect(useDashboardStore.getState().dashboards[0].id).toBe(8);
    useChatStore.getState().setSelectedWorkspaceId(8);
    vi.mocked(client.get).mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve; }));
    const convs = useChatStore.getState().loadConversations();
    useAuthStore.getState().logout(); resolveOld({ data: [{ id: 7, title: '旧账号' }] }); await convs;
    expect(useChatStore.getState().conversations).toEqual([]);
    expect(useDashboardStore.getState().dashboards).toEqual([]);
    expect(useWorkspaceStore.getState().currentWorkspaceId).toBe(0);
  });
  it('模块顺序为六项，普通用户不显示系统配置', async () => {
    useAuthStore.setState({ user: { id: 1, username: 'test', role: 'admin' } });
    const view = render(<TooltipProvider><MemoryRouter><SectionSwitcher current="workspace" /></MemoryRouter></TooltipProvider>);
    fireEvent.keyDown(screen.getByRole('button', { name: '切换模块' }), { key: 'Enter' });
    // 数据看板不再是独立模块(已收进工作空间侧栏), 一级入口为首页/工作空间/数据中台/本体平台/内容中心/系统配置
    // （本体平台按 ontology: 菜单码前缀反查、内容中心按 content: 菜单码反查，与其他模块同口径，不是硬编码“恒可见”）
    expect((await screen.findAllByRole('menuitem')).map(item => item.textContent))
      .toEqual(['首页', '工作空间', '数据中台', '本体平台', '内容中心', '系统配置']);
    // 切到非 admin 账号必须同步切权限 store（真实链路重新拉 /roles/current/permissions，unrestricted 归 false）
    act(() => {
      useAuthStore.setState({ user: { id: 2, username: 'test', role: 'user' } });
      usePermissionStore.setState({ loaded: true, unrestricted: false, perms: ['chat:use'], allowedMenus: ['workspace:chat'] });
    });
    expect(screen.queryByRole('menuitem', { name: '系统配置' })).not.toBeInTheDocument();
    // 非 admin 仅持其它 system:* 码（不在 NON_ADMIN_SYSTEM_ROUTES 放行清单内）也不显示系统配置入口
    act(() => usePermissionStore.setState({ allowedMenus: ['workspace:chat', 'system:users'] }));
    expect(screen.queryByRole('menuitem', { name: '系统配置' })).not.toBeInTheDocument();
    // 非 admin 持有已放行的 system:i18n 菜单权限 → 显示系统配置入口（侧栏/路由守卫同步放行，不做死开关）
    act(() => usePermissionStore.setState({ allowedMenus: ['workspace:chat', 'system:i18n'] }));
    expect(screen.queryByRole('menuitem', { name: '系统配置' })).toBeInTheDocument();
    view.unmount();
    act(() => usePermissionStore.setState({ loaded: false, unrestricted: true, perms: null, allowedMenus: null }));
  });
  it('没有菜单权限就不显示对应一级模块入口', async () => {
    useAuthStore.setState({ user: { id: 2, username: 'bob', role: 'viewer' } });
    usePermissionStore.setState({ loaded: true, unrestricted: false, perms: ['chat:use'], allowedMenus: ['workspace:chat'] });
    const view = render(<TooltipProvider><MemoryRouter><SectionSwitcher current="home" /></MemoryRouter></TooltipProvider>);
    fireEvent.keyDown(screen.getByRole('button', { name: '切换模块' }), { key: 'Enter' });
    const labels = (await screen.findAllByRole('menuitem')).map(i => i.textContent);
    // 无 data:* / ontology:* 菜单 → 无数据中台/本体平台入口; 其余仅保留有权限的
    expect(labels).toEqual(['首页', '工作空间']);
    view.unmount();
    usePermissionStore.setState({ loaded: false, unrestricted: true, perms: null, allowedMenus: null });
  });
  it('独立问数隐藏综合侧栏，切换工作空间保留独立模块', async () => {
    useWorkspaceStore.setState({ loaded: true, workspaces: [ws(7), ws(8)], currentWorkspaceId: 7 });
    render(<TooltipProvider><MemoryRouter initialEntries={['/ask/7']}><Path /><Routes><Route path="/ask/:workspaceId" element={<WorkspaceBoundary><WorkspaceLayout module="ask" /></WorkspaceBoundary>}><Route index element={<div>独立对话主体</div>} /></Route></Routes></MemoryRouter></TooltipProvider>);
    expect(screen.queryByRole('navigation', { name: '工作空间导航' })).not.toBeInTheDocument();
    expect(screen.getByText('独立对话主体')).toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole('button', { name: '切换工作空间' }), { key: 'Enter' });
    fireEvent.click(await screen.findByRole('menuitem', { name: /空间 8/ }));
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ask/8'));
    expect(client.get).not.toHaveBeenCalledWith('/dashboard/groups/visible');
    expect(client.get).not.toHaveBeenCalledWith('/admin/menu-tree?workspace_id=8');
  });
});

describe('看板管理域与大屏播放', () => {
  it('看板管理页不再有轮播入口：只留单看板大屏播放，设置弹窗不留死输入口', async () => {
    const rows = [board(1, 'closed', true), board(2, 'designing'), board(3), board(4)].map(d => ({ ...d, editable: true }));
    vi.mocked(client.get).mockImplementation(async url => {
      if (url === '/dashboard/groups/visible') return { data: groupsFixture() };
      if (url === '/dashboard/groups') return { data: [] };
      if (url.startsWith('/dashboard/tags')) return { data: ['经营'] };
      const m = /^\/dashboard\/(\d+)$/.exec(url);
      if (m) return { data: board(Number(m[1])) };
      if (url.startsWith('/dashboard/')) return { data: { items: rows, total: rows.length, page: 1, page_size: 20 } };
      return { data: [] };
    });
    routes('/system/dashboards');
    await screen.findByRole('button', { name: '预览 看板 3' });
    // 清单是服务端真分页取第 1 页（不再是全量拉回浏览器切片）
    expect(client.get).toHaveBeenCalledWith('/dashboard/?page=1&page_size=20');
    // 轮播入口已按需求移除（组轮播仍在工作空间「数据看板」的组合卡上，不在管理页）
    expect(screen.queryByRole('button', { name: '轮播' })).not.toBeInTheDocument();
    // 卡片「播放」仍进大屏，且大屏走响应式页面网格（按视口宽铺满 + 纵向滚动）
    const card3 = screen.getByRole('button', { name: '预览 看板 3' }).closest('article')!;
    fireEvent.click(within(card3).getByRole('button', { name: '播放' }));
    await screen.findByRole('button', { name: '退出大屏' });
    expect(screen.getByTestId('path')).toHaveTextContent('/screen/3?group=0&from=%2Fsystem%2Fdashboards');
    fireEvent.click(screen.getByRole('button', { name: '退出大屏' }));
    await screen.findByRole('button', { name: '预览 看板 3' });
    expect(screen.getByTestId('path')).toHaveTextContent('/system/dashboards');
    // 看板级 carousel_interval 已无消费方：设置弹窗不得再放一个“能填但不起作用”的轮播间隔
    fireEvent.keyDown(screen.getByRole('button', { name: '看板 3 更多操作' }), { key: 'Enter' });
    fireEvent.click(await screen.findByRole('menuitem', { name: /状态与参数设置/ }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByText(/轮播间隔/)).not.toBeInTheDocument();
    expect(within(dialog).getByText(/仅已启用看板允许播放/)).toBeInTheDocument();
  });
  it('看板管理页：角色授予的看板不提供编辑入口（仅属主/admin 可写）', async () => {
    const rows = [{ ...board(21), editable: true }, { ...board(22), editable: false }];
    vi.mocked(client.get).mockImplementation(async url => {
      if (url === '/dashboard/groups') return { data: [] };
      if (url.startsWith('/dashboard/')) return { data: { items: rows, total: rows.length, page: 1, page_size: 20 } };
      return { data: [] };
    });
    routes('/system/dashboards');
    await screen.findByRole('button', { name: '预览 看板 22' });
    expect(screen.getAllByRole('button', { name: '编辑' })).toHaveLength(1);  // 仅可写的看板有编辑
    fireEvent.keyDown(screen.getByRole('button', { name: '看板 22 更多操作' }), { key: 'Enter' });
    const items = (await screen.findAllByRole('menuitem')).map(i => i.textContent);
    expect(items.some(t => t?.includes('重命名'))).toBe(false);
    expect(items.some(t => t?.includes('删除'))).toBe(false);
    expect(items.some(t => t?.includes('仅查看'))).toBe(true);
    expect(items.some(t => t?.includes('复制'))).toBe(true);  // 复制为我的看板仍是读+建, 不改原看板
  });
  it('看板管理列表卡预览槽固定高度（与工作区数据看板同一尺寸口径）', async () => {
    routes('/system/dashboards');
    const card = (await screen.findByRole('button', { name: '预览 看板 1' })).closest('article')!;
    // 同一常量：两边只要有一处自己写高度字面量，这条护栏就该红
    expect(card.querySelector(`.${THUMB_FRAME_H}.overflow-hidden`)).toBeTruthy();
  });
  it('看板管理：卡片区滚动口自身是包含块（绝对定位后代不得把文档撑高）', async () => {
    // 缺陷类：position:absolute 后代（如 sr-only 标签）在祖先链全为 static 时以 ICB 为包含块，
    // 会越过 overflow-auto 的裁剪把 document 撑高 —— 滚轮于是把侧栏/顶栏整个系统页面一起卷走。
    // 滚动口自己 relative 才能把这些盒裁在本口内（浏览器实测：document.scrollHeight 由 4450 回到视口高）。
    routes('/system/dashboards');
    const card = await screen.findByRole('button', { name: '预览 看板 1' });
    const scroller = card.closest('.overflow-auto')!;
    expect(scroller.className).toContain('relative');
    // 可访问名改由 aria-label 承载：卡片内不再留游离的绝对定位盒
    expect(scroller.querySelector('.sr-only')).toBeNull();
    expect(screen.getAllByRole('button', { name: '播放' }).length).toBeGreaterThan(0);
  });
  it('裸播放链接无组范围时回看板清单', async () => {
    routes('/screen/2');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards'));
  });
  it('看板组合以卡片呈现：与同页看板卡片同构, 只显名称不显裸 id', async () => {
    vi.mocked(client.get).mockImplementation(async url => {
      if (url === '/dashboard/groups') return { data: [{ id: 3, name: '经营日报', description: '每日经营盘面', sort: 0, dashboard_ids: [21], role_ids: [5] }] };
      if (url === '/roles/') return { data: [{ id: 5, name: 'analyst', display_name: '数据分析师' }] };
      if (url === '/dashboard/') return { data: [board(21)] };
      if (url.startsWith('/dashboard/?')) return { data: { items: [board(21)], total: 1, page: 1, page_size: 20 } };
      return { data: [] };
    });
    const { container } = routes('/system/dashboards');
    await screen.findByRole('button', { name: '预览 看板 21' });
    // 看板组合已拆到独立 Tab：切过去才渲染
    await userEvent.click(screen.getByRole('tab', { name: '看板组合' }));
    const card = (await screen.findByRole('button', { name: '编辑组合 经营日报' })).closest('article');
    expect(card).toBeInTheDocument();
    expect(within(card!).getByText('经营日报')).toBeInTheDocument();
    expect(within(card!).getByText('每日经营盘面')).toBeInTheDocument();
    expect(within(card!).getByText('1 个看板')).toBeInTheDocument();
    expect(within(card!).getByText('1 个角色')).toBeInTheDocument();
    // 组内成员与角色显示业务名（不是裸 id），卡片网格与看板卡同一几何口径；序号就是编排顺序
    expect(within(card!).getByText('看板：1. 看板 21')).toBeInTheDocument();
    expect(within(card!).getByText('角色：数据分析师')).toBeInTheDocument();
    expect(within(card!).queryByText(/\d{3,}/)).not.toBeInTheDocument();
    expect(container.querySelector('section > div.grid')).toBeTruthy();
  });
  it('组合未绑角色时卡片显式告警（不静默显示为可用）', async () => {
    vi.mocked(client.get).mockImplementation(async url => {
      if (url === '/dashboard/groups') return { data: [{ id: 4, name: '试运行组', description: '', sort: 0, dashboard_ids: [], role_ids: [] }] };
      return { data: [] };
    });
    routes('/system/dashboards');
    await userEvent.click(await screen.findByRole('tab', { name: '看板组合' }));
    const card = (await screen.findByRole('button', { name: '编辑组合 试运行组' })).closest('article')!;
    expect(within(card).getByText('未绑角色，用户看不到')).toBeInTheDocument();
    expect(within(card).getByText('看板：尚未编排看板')).toBeInTheDocument();
    expect(within(card).getByText('角色：未分配')).toBeInTheDocument();
  });
  it('admin 即使命中旧看板载荷也显示整板刷新入口', async () => {
    useAuthStore.setState({ user: { id: 1, username: 'admin', role: 'admin' } as any });
    routes('/ws/7/dashboards/2');
    await screen.findByText('响应式网格');
    expect(await screen.findByRole('button', { name: '刷新数据' })).toBeInTheDocument();
  });
  it('看板浏览页顶栏刷新交给服务端异步任务，不再逐图刷浏览器', async () => {
    const withCharts = { ...board(2), refresh_manageable: true, refresh_config: {
      dashboard_id: 2, schedule_type: 'disabled', interval_seconds: null, cron_expression: null,
      timezone: 'Asia/Shanghai', cache_ttl_seconds: 60, is_active: false, version: 0,
      last_run_at: null, last_status: null, run_count: 0,
    }, charts: [
      { id: 21, chart_type: 'bar', sql_query: 'SELECT 1', config: {}, dashboard_id: 2 },
      { id: 22, chart_type: 'table_value', source_type: 'dataset', source_id: 9, config: {}, dashboard_id: 2 },
      { id: 23, chart_type: 'widget_search', config: {}, dashboard_id: 2 },
    ] };
    vi.mocked(client.get).mockImplementation(async url => {
      if (url === '/dashboard/groups/visible') return { data: groupsFixture() };
      if (/^\/dashboard\/2$/.test(url)) return { data: withCharts };
      if (url === '/dashboard/2/refresh-runs/9') return { data: { run_id: 9, status: 'success' } };
      const m = /^\/dashboard\/(\d+)$/.exec(url);
      if (m) return { data: board(Number(m[1])) };
      return { data: [] };
    });
    vi.mocked(client.post).mockResolvedValue({ data: { run_id: 9, status: 'queued' } } as any);
    routes('/ws/7/dashboards/2');
    await screen.findByText('响应式网格');
    await waitFor(() => expect(useDashboardStore.getState().currentId).toBe(2));
    fireEvent.click(await screen.findByRole('button', { name: '刷新数据' }));
    await waitFor(() => expect(client.post).toHaveBeenCalledWith('/dashboard/2/refresh'));
    await waitFor(() => expect(client.get).toHaveBeenCalledWith('/dashboard/2/refresh-runs/9'));
  });
  it('非法播放范围不发起看板请求', () => {
    routes('/screen/2?group=-1'); expect(screen.getByRole('alert')).toHaveTextContent('范围无效');
    expect(client.get).not.toHaveBeenCalled();
  });
  it('播放携带组与来源，只读进入并正确返回', async () => {
    routes('/ws/7/dashboards/2'); await screen.findByText('响应式网格');
    fireEvent.click(screen.getByRole('button', { name: '大屏播放' })); await screen.findByRole('button', { name: '退出大屏' });
    expect(screen.getByTestId('path')).toHaveTextContent('/screen/2?group=7&from=%2Fws%2F7%2Fdashboards%2F2');
    expect(screen.queryByRole('button', { name: '编辑外观与数据' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '退出大屏' })); await screen.findByText('响应式网格');
    expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards/2');
  });
  it('大屏顶栏刷新同样进入服务端异步任务', async () => {
    const withCharts = { ...board(2), refresh_manageable: true, refresh_config: {
      dashboard_id: 2, schedule_type: 'disabled', interval_seconds: null, cron_expression: null,
      timezone: 'Asia/Shanghai', cache_ttl_seconds: 60, is_active: false, version: 0,
      last_run_at: null, last_status: null, run_count: 0,
    }, charts: [
      { id: 21, chart_type: 'bar', sql_query: 'SELECT 1', config: {} },
      { id: 22, chart_type: 'line', semantic_query: { object: 'orders' }, config: {} },
      { id: 23, chart_type: 'widget_search', config: {} },
    ] };
    vi.mocked(client.get).mockImplementation(async url => {
      if (url === '/dashboard/groups/visible') return { data: groupsFixture() };
      if (/^\/dashboard\/2$/.test(url)) return { data: withCharts };
      if (url === '/dashboard/2/refresh-runs/9') return { data: { run_id: 9, status: 'success' } };
      const m = /^\/dashboard\/(\d+)$/.exec(url);
      if (m) return { data: board(Number(m[1])) };
      return { data: [] };
    });
    vi.mocked(client.post).mockResolvedValue({ data: { run_id: 9, status: 'queued' } } as any);
    routes('/screen/2?group=7');
    // 大屏播放已改走响应式页面网格（按宽铺满 + 纵向滚动），不再是整块缩放的像素画布
    await screen.findByText('响应式网格');
    expect(screen.queryByText('大屏画布')).not.toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: '刷新数据' }));
    await waitFor(() => expect(client.post).toHaveBeenCalledWith('/dashboard/2/refresh'));
    await waitFor(() => expect(client.get).toHaveBeenCalledWith('/dashboard/2/refresh-runs/9'));
  });
});

// 两个看板列表的缩略图必须同一渲染器：工作空间清单曾自画一套 blocks 画布，
// 而后端按 position 像素算几何、不读 config.pageLayout，导致同一看板在两侧长得不一样。
describe('静态护栏：看板缩略图唯一渲染器', () => {
  const read = (rel: string) => fs.readFileSync(path.resolve(__dirname, '../..', rel), 'utf8');
  it('工作空间两级清单复用 DashboardThumbnail，不自画预览画布', () => {
    // 看板卡/组合卡已抽到共享组件，三个页面（组合清单 / 组合展示 / 看板管理）不得各画一套几何
    for (const file of ['components/DashboardCatalogCards.tsx', 'pages/WorkspaceDashboards.tsx', 'pages/WorkspaceDashboardGroup.tsx']) {
      const source = read(file);
      expect(source, `${file} 必须走共享看板卡`).toMatch(/DashboardCatalogCards|<DashboardThumbnail/);
    }
    const cards = read('components/DashboardCatalogCards.tsx');
    expect(cards).toMatch(/<DashboardThumbnail/);
    expect(cards).not.toMatch(/aspectRatio/);   // 高宽比由唯一渲染器自己算
    expect(cards).not.toMatch(/blocks\.map/);   // 不再消费后端算好的区块
  });
  it('目录契约只下发每图几何 + 网格布局摘要，不再下发 blocks', () => {
    const catalog = read('lib/dashboardCatalog.ts');
    expect(catalog).not.toMatch(/PreviewBlock/);
    expect(catalog).toMatch(/pageLayout/);
  });
});
