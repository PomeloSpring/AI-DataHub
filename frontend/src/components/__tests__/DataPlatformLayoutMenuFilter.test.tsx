// 数据中台侧栏的菜单显隐回归（重点锁新加入的 data:decisions）。
//
// 口径来源 menu-permission-sync §2.4/§2.5：
// * 显隐一律走 `menuAccess.allowed(toMenuKey(path))` + `pruneEmptySections`，
//   不允许页面自己再写一套"我看得到吗"的判断；
// * 角色页的菜单分组/名称/顺序必须与实际导航逐项一致 —— 所以这里同时锁
//   「决策建议」在「数据资产」段内的位置（与 adh_menu_registry 的 sort=8 对齐），
//   段名口径见 docker/mysql/data_assets_section_migration.sql，
//   「关系图谱」下线口径见 docker/mysql/knowledge_graph_page_retire_migration.sql。
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import DataPlatformLayout, { DATA_PLATFORM_MENU_ITEMS, toMenuKey } from '../DataPlatformLayout';
import { TooltipProvider } from '../ui/tooltip';
import client from '@/api/client';
import { usePermissionStore } from '@/stores/permissionStore';
import { useAuthStore } from '@/stores/authStore';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { DATA_MENU_ENTRIES } from '@/lib/menuRegistry';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

function Path() {
  const location = useLocation();
  return <output data-testid="path">{location.pathname}</output>;
}

function renderLayout(path = '/data/metrics') {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[path]}>
        <Path />
        <Routes>
          <Route path="/data" element={<DataPlatformLayout />}>
            <Route path="metrics" element={<div>页面：指标与维度</div>} />
            <Route path="decisions" element={<div>页面：决策树配置</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </TooltipProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(client.get).mockImplementation(async (url: string) => ({
    data: url === '/admin/brand' ? { show_icon: true, show_text: true, app_name: 'AI-DataHub' } : [],
  }));
  useAuthStore.setState({ user: { id: 1, username: 'test', role: 'analyst' } as any });
  // 菜单守卫的跨模块兜底会读工作空间清单；reset() 同时作废上一个用例在途的请求
  // （否则它的响应会落到本用例：loaded 置真 → 落点从“等待”变成工作空间路由）。
  useWorkspaceStore.getState().reset();
});
afterEach(() => cleanup());

const CATALOG = ['data:metrics', 'data:decisions'];

describe('数据中台侧栏按菜单码显隐', () => {
  it('未授权 data:decisions 时不出现「决策建议」（菜单码就是唯一真值源）', () => {
    usePermissionStore.setState({
      loaded: true, unrestricted: false, allowedMenus: ['data:metrics'], perms: [],
    });
    renderLayout();
    expect(screen.getByText('指标与维度')).toBeInTheDocument();
    expect(screen.queryByText('决策建议')).not.toBeInTheDocument();
  });

  it('授权后出现在「数据资产」段最后，并可点进 /data/decisions', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: CATALOG, perms: ['decision:manage'] });
    renderLayout();
    const nav = screen.getByRole('navigation', { name: '数据中台导航' });
    const labels = within(nav).getAllByRole('button').map(b => b.textContent?.trim()).filter(Boolean);
    expect(labels).toEqual(['指标与维度', '决策建议']);
    fireEvent.click(within(nav).getByText('决策建议').closest('button')!);
    expect(screen.getByTestId('path')).toHaveTextContent('/data/decisions');
  });

  it('只授决策建议时「数据资产」段标题仍出现（pruneEmptySections 只删空段）', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['data:decisions'], perms: ['decision:manage'] });
    renderLayout();
    expect(screen.getByText('数据资产')).toBeInTheDocument();
    expect(screen.getByText('决策建议')).toBeInTheDocument();
    expect(screen.queryByText('指标与维度')).not.toBeInTheDocument();
  });

  it('权限未就绪时只渲染骨架，不先把无权限菜单画出来再抽走', () => {
    usePermissionStore.setState({ loaded: false, unrestricted: true, allowedMenus: null, perms: null });
    renderLayout();
    expect(screen.getByLabelText('菜单加载中')).toBeInTheDocument();
    expect(screen.queryByText('决策建议')).not.toBeInTheDocument();
    expect(screen.queryByText('数据资产')).not.toBeInTheDocument();
  });

  it('admin（unrestricted）全部可见，无需逐个勾码', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: true, allowedMenus: null, perms: null });
    renderLayout();
    expect(screen.getByText('决策建议')).toBeInTheDocument();
    // 关系图谱已并入「本体建模」的 graph 页签（2026-11-25，knowledge_graph_page_retire_migration.sql），
    // 侧栏不得再出现这个入口（否则一处入口在侧栏、一处在页内，人要在两处找）
    expect(screen.queryByText('关系图谱')).not.toBeInTheDocument();
    // 进化中心已并入「本体建模」页内页签（2026-11-21，evolution_center_merge_migration.sql），
    // 侧栏不得再出现这个入口（否则一处入口在侧栏、一处在页内，人要在两处找）
    expect(screen.queryByText('进化中心')).not.toBeInTheDocument();
    // 「建模待办」已并入「本体建模」页内页签（用户 2026-11-19），侧栏不得再出现这个入口
    expect(screen.queryByText('建模待办')).not.toBeInTheDocument();
  });

  it('进化中心不再是侧栏入口：只授 evolution:read 时侧栏不出现（入口在本体建模页内）', () => {
    usePermissionStore.setState({
      loaded: true, unrestricted: false,
      allowedMenus: ['data:datasets', 'data:ontology', 'data:metrics'],
      perms: ['evolution:read'],
    });
    renderLayout();
    const nav = screen.getByRole('navigation', { name: '数据中台导航' });
    const labels = within(nav).getAllByRole('button').map(b => b.textContent?.trim()).filter(Boolean);
    expect(labels).toEqual(['数据集', '本体建模', '指标与维度']);
    expect(within(nav).queryByText('进化中心')).not.toBeInTheDocument();
  });
});

describe('全局落点清单与数据中台侧栏逐项一致', () => {
  it('顺序 / 路由 / menu_key 必须与 lib/menuRegistry 一致（漂移会让兜底落到错页）', () => {
    const fromSidebar = DATA_PLATFORM_MENU_ITEMS.flatMap(item => (
      typeof item.key === 'string' ? [{ menuKey: toMenuKey(item.key), path: item.key, hidden: false }] : []
    ));
    expect(fromSidebar).toEqual(
      DATA_MENU_ENTRIES.map(e => ({ menuKey: e.menuKey, path: e.path, hidden: !!e.hidden })),
    );
  });
});

describe('跳进没有菜单权限的模块 → 落到有权限菜单清单里第一个', () => {
  it('模块根：没有任何 data: 菜单时落到清单第一个（不再一律打回首页）', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['content:drafts'], perms: [] });
    renderLayout('/data');
    expect(screen.getByTestId('path')).toHaveTextContent('/content/drafts');
  });

  it('无权限菜单页（手输 URL / 旧书签）同样落到清单第一个', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['content:drafts'], perms: [] });
    renderLayout('/data/metrics');
    expect(screen.getByTestId('path')).toHaveTextContent('/content/drafts');
  });

  it('第一个可进项是工作空间菜单时落具体空间路由', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['workspace:chat'], perms: [] });
    useWorkspaceStore.setState({
      loaded: true, loading: false, currentWorkspaceId: 7,
      workspaces: [{ id: 7, name: '空间 7', user_default: true }],
    } as any);
    renderLayout('/data');
    expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/chat');
  });

  it('工作空间清单未就绪时先等（不得把人错落到后面的模块或首页）', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['workspace:chat'], perms: [] });
    // 工作空间接口在途（永不返回）：守卫必须停在 loading，而不是判「没有工作空间」改落别处
    vi.mocked(client.get).mockImplementation((url: string) => {
      if (url === '/workspaces') return new Promise(() => {}) as any;
      return Promise.resolve({
        data: url === '/admin/brand' ? { show_icon: true, show_text: true, app_name: 'AI-DataHub' } : [],
      }) as any;
    });
    renderLayout('/data');
    // 主区骨架（ModuleMenuOutlet 的 loading 态）；侧栏/顶栏另有 role=status，故限定在 main 内
    expect(document.querySelector('main [role="status"]')).not.toBeNull();
    expect(screen.getByTestId('path').textContent).toBe('/data');
  });

  it('模块内还有可进项时不走跨模块兜底', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['data:metrics', 'content:drafts'], perms: [] });
    renderLayout('/data');
    expect(screen.getByTestId('path')).toHaveTextContent('/data/metrics');
  });

  it('一个菜单权限都没有 → 仍落首页（无人可落时不编造落点）', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: [], perms: [] });
    renderLayout('/data');
    expect(screen.getByTestId('path')).toHaveTextContent('/home');
  });
});
