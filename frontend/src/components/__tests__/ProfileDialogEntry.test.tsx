import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import WorkspaceLayout from '../WorkspaceLayout';
import DataPlatformLayout from '../DataPlatformLayout';
import { TooltipProvider } from '../ui/tooltip';
import client from '@/api/client';
import { usePermissionStore } from '@/stores/permissionStore';
import { useAuthStore } from '@/stores/authStore';
import { useWorkspaceStore, type Workspace } from '@/stores/workspaceStore';

vi.mock('@/api/client', () => ({ default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() } }));

/**
 * 个人设置入口回归：必须开弹窗，不能整页跳转。
 *
 * 背景（缺陷）：顶栏用户下拉的「个人设置」原先 navigate 到 /profile，
 * 把手头的东西（问数会话、看板、数据中台页面）整个替换掉，看完设置回不到原处。
 * 现口径：入口只开弹窗，当前页面原样留在下面；/profile 路由保留仅为兼容书签与旧链接。
 */

const ws = { id: 7, name: '空间 7', user_default: true } as Workspace;

const mockGet = (url: string) => {
  if (url === '/admin/brand') {
    return Promise.resolve({ data: { show_icon: true, show_text: true, app_name: 'AI-DataHub' } });
  }
  if (url === '/users/me') {
    return Promise.resolve({
      data: { id: 1, username: 'test', email: 't@example.com', phone: '', status: 'active', role_name: '管理员' },
    });
  }
  if (url === '/users/me/preferences') return Promise.resolve({ data: { cloud_sync_enabled: true } });
  return Promise.resolve({ data: [] });
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(client.get).mockImplementation(mockGet as never);
  useAuthStore.setState({ user: { id: 1, username: 'test', role: 'viewer' } as never });
  useWorkspaceStore.setState({ loaded: true, workspaces: [ws], currentWorkspaceId: 7 } as never);
  usePermissionStore.setState({ loaded: true, unrestricted: true, allowedMenus: null, perms: null });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

/** 打开用户下拉并点「个人设置」 */
const openProfile = async () => {
  await userEvent.click(await screen.findByLabelText('用户菜单'));
  await userEvent.click(await screen.findByText('个人设置'));
};

describe('个人设置入口：开弹窗，不覆盖当前页面', () => {
  it('工作空间：点「个人设置」开弹窗，问数页原样留在下面', async () => {
    render(
      <TooltipProvider>
        <MemoryRouter initialEntries={['/ws/7/chat']}>
          <Routes>
            <Route path="/ws/:workspaceId" element={<WorkspaceLayout />}>
              <Route path="chat" element={<div>对话主体</div>} />
              <Route path="profile" element={<div>个人设置路由页</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </TooltipProvider>,
    );
    await openProfile();

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('账号信息')).toBeInTheDocument();
    // 当前页面没被换掉，也没跳到 /profile
    expect(screen.getByText('对话主体')).toBeInTheDocument();
    expect(screen.queryByText('个人设置路由页')).not.toBeInTheDocument();

    // 关掉后仍在原页面
    await userEvent.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(screen.getByText('对话主体')).toBeInTheDocument();
  });

  it('数据中台：同样开弹窗，不跳 /data/profile', async () => {
    render(
      <TooltipProvider>
        <MemoryRouter initialEntries={['/data/datasources']}>
          <Routes>
            <Route path="/data" element={<DataPlatformLayout />}>
              <Route path="datasources" element={<div>数据源页</div>} />
              <Route path="profile" element={<div>个人设置路由页</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </TooltipProvider>,
    );
    await openProfile();

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('账号信息')).toBeInTheDocument();
    expect(screen.getByText('数据源页')).toBeInTheDocument();
    expect(screen.queryByText('个人设置路由页')).not.toBeInTheDocument();
  });
});
