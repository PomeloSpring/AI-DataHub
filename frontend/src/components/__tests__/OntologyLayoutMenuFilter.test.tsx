// 本体平台侧栏的菜单显隐回归（一级模块 /ontology/*）。
//
// 口径来源 menu-permission-sync §1/§2：
// * 显隐一律走 `menuAccess.allowed(toMenuKey(path))` + `pruneEmptySections`，
//   不允许页面自己再写一套"我看得到吗"的判断；
// * 菜单/权限真值见 docker/mysql/ontology_platform_menu_migration.sql：
//   本体建模段 modeling→graph；语义层段 metrics→glossary→tags；治理段 health→evolution；
// * 模块零权限时**不**走跨模块兜底悄悄弹走，而是主区显式提示缺哪些权限码（fail-loud）。
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import OntologyLayout, { ONTOLOGY_MENU_ITEMS, toMenuKey } from '@/pages/catalog/OntologyLayout';
import { TooltipProvider } from '../ui/tooltip';
import client from '@/api/client';
import { usePermissionStore } from '@/stores/permissionStore';
import { useAuthStore } from '@/stores/authStore';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { ONTOLOGY_MENU_ENTRIES } from '@/lib/menuRegistry';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

function Path() {
  const location = useLocation();
  return <output data-testid="path">{location.pathname}</output>;
}

function renderLayout(path = '/ontology/modeling') {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[path]}>
        <Path />
        <Routes>
          <Route path="/ontology" element={<OntologyLayout />}>
            <Route path="modeling" element={<div>页面：本体建模</div>} />
            <Route path="graph" element={<div>页面：关系图谱</div>} />
            <Route path="metrics" element={<div>页面：指标与维度</div>} />
            <Route path="glossary" element={<div>页面：业务术语</div>} />
            <Route path="tags" element={<div>页面：标签管理</div>} />
            <Route path="health" element={<div>页面：建模体检</div>} />
            <Route path="evolution" element={<div>页面：进化中心</div>} />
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
  useWorkspaceStore.getState().reset();
});
afterEach(() => cleanup());

const CATALOG = [
  'ontology:modeling', 'ontology:graph', 'ontology:metrics',
  'ontology:glossary', 'ontology:tags', 'ontology:health', 'ontology:evolution',
];

describe('本体平台侧栏按菜单码显隐', () => {
  it('未授权 ontology:metrics 时不出现「指标与维度」（菜单码就是唯一真值源）', () => {
    usePermissionStore.setState({
      loaded: true, unrestricted: false, allowedMenus: ['ontology:modeling'], perms: [],
    });
    renderLayout();
    const nav = screen.getByRole('navigation', { name: '本体平台导航' });
    // 段标题与菜单项同名「本体建模」（adh_menu_registry.section 口径），故用 getAllByText
    expect(within(nav).getAllByText('本体建模').length).toBeGreaterThan(0);
    expect(within(nav).queryByText('关系图谱')).not.toBeInTheDocument();
    expect(within(nav).queryByText('指标与维度')).not.toBeInTheDocument();
    expect(within(nav).queryByText('业务术语')).not.toBeInTheDocument();
    expect(within(nav).queryByText('标签管理')).not.toBeInTheDocument();
  });

  it('授权全部后按侧栏顺序出现，并可点进 /ontology/metrics', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: CATALOG, perms: [] });
    renderLayout();
    const nav = screen.getByRole('navigation', { name: '本体平台导航' });
    const labels = within(nav).getAllByRole('button').map(b => b.textContent?.trim()).filter(Boolean);
    expect(labels).toEqual(['本体建模', '关系图谱', '指标与维度', '业务术语', '标签管理', '建模体检', '进化中心']);
    fireEvent.click(within(nav).getByText('指标与维度').closest('button')!);
    expect(screen.getByTestId('path')).toHaveTextContent('/ontology/metrics');
  });

  it('只授语义层菜单时只保留「语义层」段标题（pruneEmptySections 只删空段）', () => {
    usePermissionStore.setState({
      loaded: true, unrestricted: false, allowedMenus: ['ontology:metrics'], perms: ['metrics:read'],
    });
    renderLayout('/ontology/metrics');
    const nav = screen.getByRole('navigation', { name: '本体平台导航' });
    expect(within(nav).getByText('语义层')).toBeInTheDocument();
    expect(within(nav).getByText('指标与维度')).toBeInTheDocument();
    expect(within(nav).queryByText('治理')).not.toBeInTheDocument();
    expect(within(nav).queryByText('关系图谱')).not.toBeInTheDocument();
  });

  it('权限未就绪时只渲染骨架，不先把无权限菜单画出来再抽走', () => {
    usePermissionStore.setState({ loaded: false, unrestricted: true, allowedMenus: null, perms: null });
    renderLayout();
    expect(screen.getByLabelText('菜单加载中')).toBeInTheDocument();
    expect(screen.queryByText('指标与维度')).not.toBeInTheDocument();
    expect(screen.queryByText('语义层')).not.toBeInTheDocument();
  });

  it('admin（unrestricted）全部可见：三段首项按登记顺序', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: true, allowedMenus: null, perms: null });
    renderLayout();
    const nav = screen.getByRole('navigation', { name: '本体平台导航' });
    const labels = within(nav).getAllByRole('button').map(b => b.textContent?.trim()).filter(Boolean);
    expect(labels).toEqual(['本体建模', '关系图谱', '指标与维度', '业务术语', '标签管理', '建模体检', '进化中心']);
    for (const section of ['语义层', '治理']) {
      expect(within(nav).getByText(section)).toBeInTheDocument();
    }
  });

  it('零权限时不悄悄弹去别的模块，主区显式提示缺哪些权限码', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: [], perms: [] });
    renderLayout('/ontology/metrics');
    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('当前角色没有本体平台的菜单权限');
    expect(alert).toHaveTextContent('ontology:read');
    expect(alert).toHaveTextContent('metrics:read');
    // 守卫被显式关掉：不得把人重定向到别的模块/首页
    expect(screen.getByTestId('path')).toHaveTextContent('/ontology/metrics');
    const nav = screen.getByRole('navigation', { name: '本体平台导航' });
    expect(within(nav).queryAllByRole('button')).toHaveLength(0);
  });
});

describe('全局落点清单与本体平台侧栏逐项一致', () => {
  it('顺序 / 路由 / menu_key 必须与 lib/menuRegistry 一致（漂移会让兜底落到错页）', () => {
    const fromSidebar = ONTOLOGY_MENU_ITEMS.flatMap(item => (
      typeof item.key === 'string' ? [{ menuKey: toMenuKey(item.key), path: item.key, hidden: false }] : []
    ));
    expect(fromSidebar).toEqual(
      ONTOLOGY_MENU_ENTRIES.map(e => ({ menuKey: e.menuKey, path: e.path, hidden: !!e.hidden })),
    );
  });
});

describe('跳进没有菜单权限的页面 → 落到模块内有权限菜单清单里第一个', () => {
  it('模块根 /ontology 落到首个可进项', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['ontology:metrics'], perms: [] });
    renderLayout('/ontology');
    expect(screen.getByTestId('path')).toHaveTextContent('/ontology/metrics');
  });

  it('模块内还有其它可进项时不落到别的模块', () => {
    usePermissionStore.setState({
      loaded: true, unrestricted: false, allowedMenus: ['ontology:modeling', 'data:datasets'], perms: [],
    });
    renderLayout('/ontology/metrics');
    expect(screen.getByTestId('path')).toHaveTextContent('/ontology/modeling');
  });
});
