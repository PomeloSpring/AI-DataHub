// 系统配置侧栏的菜单显隐回归（重点锁 2026-11-21 进化中心迁出）。
//
// 口径来源 menu-permission-sync §1/§2.5：
// * 页面挪模块 = 路由 + 侧栏 + 菜单登记 + 权限点归属同批改，任一漏改都会留下
//   "两处入口"或"配了看不见"；
// * 这里锁系统侧栏**不再**出现「进化中心」（已迁到本体平台「治理」段，
//   /ontology/evolution），同时确认系统配置自身的项（评测中心等）没被连带删掉。
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import SystemLayout, { NON_ADMIN_SYSTEM_ROUTES, SYSTEM_MENU_ITEMS, toMenuKey } from '../SystemLayout';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { TooltipProvider } from '../ui/tooltip';
import client from '@/api/client';
import { usePermissionStore } from '@/stores/permissionStore';
import { useAuthStore } from '@/stores/authStore';
import { SYSTEM_MENU_ENTRIES } from '@/lib/menuRegistry';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

function renderLayout() {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={['/system/eval']}>
        <Routes>
          <Route path="/system" element={<SystemLayout />}>
            <Route path="eval" element={<div>页面：评测中心</div>} />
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
  useAuthStore.setState({ user: { id: 1, username: 'test', role: 'admin' } as any });
  useWorkspaceStore.setState({
    workspaces: [{ id: 5, name: '默认工作空间', user_default: true }] as any,
    loaded: true,
    loading: false,
    currentWorkspaceId: 5,
  });
});
afterEach(() => {
  cleanup();
  useWorkspaceStore.setState({ workspaces: [], loaded: false, loading: false, currentWorkspaceId: undefined });
});

describe('系统配置侧栏不再承载进化中心', () => {
  it('侧栏不出现「进化中心」（已迁至本体平台 /ontology/evolution）', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: true, allowedMenus: null, perms: null });
    renderLayout();
    const nav = screen.getByRole('navigation', { name: '系统配置导航' });
    expect(within(nav).queryByText('进化中心')).not.toBeInTheDocument();
  });

  it('系统配置自身的项仍在（迁移只摘一项，不得连带删掉邻居）', () => {
    usePermissionStore.setState({ loaded: true, unrestricted: true, allowedMenus: null, perms: null });
    renderLayout();
    const nav = screen.getByRole('navigation', { name: '系统配置导航' });
    expect(within(nav).getByText('评测中心')).toBeInTheDocument();
    expect(within(nav).getByText('LLM 可观测')).toBeInTheDocument();
    expect(within(nav).getByText('系统设置')).toBeInTheDocument();
  });

  it('权限未就绪时只渲染骨架，不先把菜单画出来再抽走', () => {
    usePermissionStore.setState({ loaded: false, unrestricted: true, allowedMenus: null, perms: null });
    renderLayout();
    expect(screen.getByLabelText('菜单加载中')).toBeInTheDocument();
    expect(screen.queryByText('评测中心')).not.toBeInTheDocument();
  });
});

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-probe">{loc.pathname}</div>;
}

function renderNonAdminAt(initialEntry: string) {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <LocationProbe />
        <Routes>
          <Route path="/system" element={<SystemLayout />}>
            <Route path="embeds" element={<div>页面：看板嵌入</div>} />
            <Route path="i18n" element={<div>页面：多语言管理</div>} />
            <Route path="users" element={<div>页面：用户管理</div>} />
            <Route path="eval" element={<div>页面：评测中心</div>} />
          </Route>
          <Route path="/ws/:workspaceId/chat" element={<div>页面：工作空间对话</div>} />
          <Route path="/home" element={<div>页面：首页</div>} />
        </Routes>
      </MemoryRouter>
    </TooltipProvider>,
  );
}

describe('非 admin 精确放行：仅开放 /system/embeds 与 /system/i18n', () => {
  it('常量白名单仅含看板嵌入与多语言管理两项（持码才可进，其余 /system/* 仍 admin-only）', () => {
    expect(NON_ADMIN_SYSTEM_ROUTES).toEqual(['/system/embeds', '/system/i18n']);
  });

  it('持 system:embeds 的非 admin 侧栏只见「集成配置 → 看板嵌入」且能停在 /system/embeds', async () => {
    useAuthStore.setState({ user: { id: 2, username: 'analyst', role: 'analyst' } as any });
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['system:embeds', 'system:eval'], perms: ['embed:read'] } as any);
    renderNonAdminAt('/system/embeds');
    const nav = await screen.findByRole('navigation', { name: '系统配置导航' });
    expect(within(nav).getByText('看板嵌入')).toBeInTheDocument();
    expect(within(nav).getByText('集成配置')).toBeInTheDocument();
    // 即便误授了 system:eval 码，非 admin 也不展示也不放行其它 /system/*
    expect(within(nav).queryByText('评测中心')).not.toBeInTheDocument();
    expect(within(nav).queryByText('用户管理')).not.toBeInTheDocument();
    expect(within(nav).queryByText('多语言管理')).not.toBeInTheDocument();
    expect(await screen.findByText('页面：看板嵌入')).toBeInTheDocument();
    expect(screen.getByTestId('location-probe').textContent).toBe('/system/embeds');
  });

  it('非 admin 持 system:embeds 也进不去 /system/users，且不渲染越权 Outlet', async () => {
    useAuthStore.setState({ user: { id: 2, username: 'analyst', role: 'analyst' } as any });
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['system:embeds'], perms: ['embed:read'] } as any);
    renderNonAdminAt('/system/users');
    expect(screen.queryByText('页面：用户管理')).not.toBeInTheDocument();
    // 模块内唯一可进 /system/embeds（inModule 优先于全局兜底）
    expect(await screen.findByText('页面：看板嵌入')).toBeInTheDocument();
    expect(screen.getByTestId('location-probe').textContent).toBe('/system/embeds');
  });

  it('非 admin 持 system:i18n（i18n:read）可见「可视化配置 → 多语言管理」并停在 /system/i18n', async () => {
    useAuthStore.setState({ user: { id: 3, username: 'translator', role: 'analyst' } as any });
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['system:i18n'], perms: ['i18n:read'] } as any);
    renderNonAdminAt('/system/i18n');
    const nav = await screen.findByRole('navigation', { name: '系统配置导航' });
    expect(within(nav).getByText('可视化配置')).toBeInTheDocument();
    expect(within(nav).getByText('多语言管理')).toBeInTheDocument();
    expect(within(nav).queryByText('看板嵌入')).not.toBeInTheDocument();
    expect(within(nav).queryByText('UI 字模库')).not.toBeInTheDocument();
    expect(await screen.findByText('页面：多语言管理')).toBeInTheDocument();
    expect(screen.getByTestId('location-probe').textContent).toBe('/system/i18n');
  });

  it('非 admin 未持 system:i18n 访问 /system/i18n 同样被拦回安全落点', async () => {
    useAuthStore.setState({ user: { id: 3, username: 'translator', role: 'analyst' } as any });
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['workspace:chat'], perms: [] } as any);
    renderNonAdminAt('/system/i18n');
    expect(screen.queryByText('页面：多语言管理')).not.toBeInTheDocument();
    expect(await screen.findByText('页面：工作空间对话')).toBeInTheDocument();
  });

  it('非 admin 误授其它 system:* 码（如 system:users）访问 /system/users 仍被拦回安全落点', async () => {
    useAuthStore.setState({ user: { id: 2, username: 'analyst', role: 'analyst' } as any });
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['system:embeds', 'system:users', 'workspace:chat'], perms: ['embed:read'] } as any);
    renderNonAdminAt('/system/users');
    expect(screen.queryByText('页面：用户管理')).not.toBeInTheDocument();
    expect(await screen.findByText('页面：工作空间对话')).toBeInTheDocument();
    expect(screen.getByTestId('location-probe').textContent).toBe('/ws/5/chat');
  });

  it('无 system:embeds 的非 admin 访问 /system/embeds 导回其有权限的工作空间，不回环也不画菜单', async () => {
    useAuthStore.setState({ user: { id: 2, username: 'analyst', role: 'analyst' } as any });
    usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: ['workspace:chat'], perms: [] } as any);
    renderNonAdminAt('/system/embeds');
    expect(screen.queryByText('页面：看板嵌入')).not.toBeInTheDocument();
    expect(await screen.findByText('页面：工作空间对话')).toBeInTheDocument();
    expect(screen.getByTestId('location-probe').textContent).toBe('/ws/5/chat');
  });
});

describe('全局落点清单与系统配置侧栏逐项一致', () => {
  it('顺序 / 路由 / menu_key / hidden 必须与 lib/menuRegistry 一致（漂移会让兜底落到错页）', () => {
    const fromSidebar = SYSTEM_MENU_ITEMS.flatMap(item => (
      typeof item.key === 'string'
        ? [{ menuKey: toMenuKey(item.key), path: item.key, hidden: !!(item as any).hidden }]
        : []
    ));
    expect(fromSidebar).toEqual(
      SYSTEM_MENU_ENTRIES.map(e => ({ menuKey: e.menuKey, path: e.path, hidden: !!e.hidden })),
    );
  });

  it('多语言管理菜单位于 UI 字模库与模板中心之间，labelKey 与语言包键一致', () => {
    const keys = SYSTEM_MENU_ITEMS
      .map((i) => (i as { key?: string }).key)
      .filter((k): k is string => typeof k === 'string');
    const i = keys.indexOf('/system/i18n');
    expect(i).toBeGreaterThan(keys.indexOf('/system/vis-library'));
    expect(i).toBeLessThan(keys.indexOf('/system/report-templates'));
    const item = SYSTEM_MENU_ITEMS.find((it: any) => it.key === '/system/i18n') as any;
    expect(item.labelKey).toBe('system.i18n');
    expect(toMenuKey('/system/i18n')).toBe('system:i18n');
  });
});