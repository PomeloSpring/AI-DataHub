// 模块菜单守卫回归：进入「没有对应菜单权限」的模块/页面时，
// 落到**侧栏顺序里第一个有权限的菜单项**（顺序 = adh_menu_registry.sort，与用户看到的侧栏一致）。
//
// 历史缺陷：/data 写死跳 /data/datasources、/system 写死跳 /system/models、/ws/:id 写死跳 chat，
// 角色没有该菜单权限时会被带进一个侧栏无入口、接口 403 的空壳页。
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import DataPlatformLayout from '../DataPlatformLayout';
import WorkspaceLayout from '../WorkspaceLayout';
import { TooltipProvider } from '../ui/tooltip';
import client from '@/api/client';
import { usePermissionStore } from '@/stores/permissionStore';
import { useAuthStore } from '@/stores/authStore';
import { useWorkspaceStore, type Workspace } from '@/stores/workspaceStore';

vi.mock('@/api/client', () => ({ default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() } }));

const ws = { id: 7, name: '空间 7', user_default: true } as Workspace;

function Path() { const location = useLocation(); return <output data-testid="path">{location.pathname}</output>; }

const grant = (menus: string[]) =>
  usePermissionStore.setState({ loaded: true, unrestricted: false, allowedMenus: menus, perms: [] });

function renderData(path: string) {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[path]}>
        <Path />
        <Routes>
          <Route path="/data" element={<DataPlatformLayout />}>
            <Route index element={<div>数据中台落地</div>} />
            <Route path="datasources" element={<div>页面：数据源</div>} />
            <Route path="tables" element={<div>页面：数据表</div>} />
            <Route path="datasets" element={<div>页面：数据集</div>} />
            <Route path="datasets/:id" element={<div>页面：数据集详情</div>} />
            <Route path="decisions" element={<div>页面：决策建议</div>} />
            <Route path="profile" element={<div>页面：个人设置</div>} />
          </Route>
          <Route path="/home" element={<div>首页</div>} />
        </Routes>
      </MemoryRouter>
    </TooltipProvider>,
  );
}

function renderWs(path: string) {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[path]}>
        <Path />
        <Routes>
          <Route path="/ws/:workspaceId" element={<WorkspaceLayout />}>
            <Route index element={<div>工作空间落地</div>} />
            <Route path="chat" element={<div>页面：智能问数</div>} />
            <Route path="dashboards" element={<div>页面：数据看板</div>} />
            <Route path="reports" element={<div>页面：报告中心</div>} />
            <Route path="profile" element={<div>页面：个人设置</div>} />
          </Route>
          <Route path="/home" element={<div>首页</div>} />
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
  useWorkspaceStore.setState({ loaded: true, workspaces: [ws], currentWorkspaceId: 7 } as any);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('数据中台：没有菜单权限时落到第一个可进项', () => {
  it('模块根 /data 落到侧栏顺序里第一个有权限的菜单（不再写死跳数据源）', async () => {
    // 侧栏顺序：数据源 → 数据表 → … → 数据集；只授 tables/datasets 时第一个可进项是数据表
    grant(['data:datasets', 'data:tables']);
    renderData('/data');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/data/tables'));
    expect(screen.getByText('页面：数据表')).toBeInTheDocument();
  });

  it('直接访问无权限菜单页（手输 URL / 旧书签）也落到第一个可进项', async () => {
    grant(['data:decisions']);
    renderData('/data/datasources');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/data/decisions'));
    expect(screen.queryByText('页面：数据源')).not.toBeInTheDocument();
  });

  it('有权限的菜单页原样放行（含其详情子路由）', async () => {
    grant(['data:datasets']);
    renderData('/data/datasets/9');
    await waitFor(() => expect(screen.getByText('页面：数据集详情')).toBeInTheDocument());
    expect(screen.getByTestId('path')).toHaveTextContent('/data/datasets/9');
  });

  it('未登记菜单的路由（个人设置等）不归守卫管，模块零权限也照常进', async () => {
    grant([]);
    renderData('/data/profile');
    await waitFor(() => expect(screen.getByText('页面：个人设置')).toBeInTheDocument());
    expect(screen.getByTestId('path')).toHaveTextContent('/data/profile');
  });

  it('模块内一个可进项都没有 → 跳首页，不把人关在空白布局里', async () => {
    grant([]);
    renderData('/data');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/home'));
    expect(screen.getByText('首页')).toBeInTheDocument();
  });

  it('权限清单未就绪时既不跳也不放行（不把无权限页先画出来再抽走）', () => {
    usePermissionStore.setState({ loaded: false, unrestricted: true, allowedMenus: null, perms: null });
    renderData('/data/datasources');
    expect(screen.getByTestId('path')).toHaveTextContent('/data/datasources');
    expect(screen.queryByText('页面：数据源')).not.toBeInTheDocument();
  });

  it('admin（unrestricted）落点仍是侧栏第一项，行为不变', async () => {
    usePermissionStore.setState({ loaded: true, unrestricted: true, allowedMenus: null, perms: null });
    renderData('/data');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/data/datasources'));
  });
});

describe('工作空间：没有菜单权限时落到第一个可进项', () => {
  it('模块根 /ws/:id 无 chat 权限时落到第一个可进项', async () => {
    grant(['workspace:reports']);
    renderWs('/ws/7');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/reports'));
  });

  it('直接访问无权限菜单页同样落到第一个可进项', async () => {
    grant(['workspace:dashboards']);
    renderWs('/ws/7/chat');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/dashboards'));
  });

  it('有 chat 权限时落点不变（仍是智能问数）', async () => {
    grant(['workspace:chat', 'workspace:dashboards']);
    renderWs('/ws/7');
    await waitFor(() => expect(screen.getByTestId('path')).toHaveTextContent('/ws/7/chat'));
  });
});
