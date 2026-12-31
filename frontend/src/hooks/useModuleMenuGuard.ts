import { useEffect, useMemo } from 'react';
import { useLocation, useParams } from 'react-router-dom';
import { useMenuAccess } from './useMenuAccess';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { firstAllowedMenuPath, resolveMenuGuard, type GuardMenuItem, type MenuGuardVerdict } from '@/lib/menuUtils';
import { resolveGlobalMenuFallback } from '@/lib/menuRegistry';

/**
 * 模块级菜单守卫（四套 Layout 共用）：模块根路由与无权限菜单页统一落到
 * 「侧栏顺序里第一个有权限的菜单项」；该模块一个可进项都没有时，落到
 * 「用户有权限的菜单清单里的第一个」（跨模块，顺序与路由见 lib/menuRegistry.ts）。
 * 判定细节见 lib/menuUtils.ts 的 resolveMenuGuard。
 *
 * enabled=false 用于「该布局不走菜单裁决」的场景（如 WorkspaceLayout 的 ask 独立模式）。
 * SystemLayout 对非 admin 同样启用守卫（items 传 NON_ADMIN_SYSTEM_ROUTES 子集）。
 */
export function useModuleMenuGuard<T extends GuardMenuItem>(opts: {
  items: readonly T[];
  toMenuKey: (routeKey: string) => string;
  rootPath?: string;
  enabled?: boolean;
  /** 整个菜单清单里一个可进项都没有时的去向（默认首页） */
  noAccessPath?: string;
}): MenuGuardVerdict {
  const menuAccess = useMenuAccess();
  const { pathname } = useLocation();
  const params = useParams();
  const { items, toMenuKey, rootPath, enabled = true, noAccessPath = '/home' } = opts;

  // 跨模块兜底需要工作空间 id（工作空间菜单的路由带 id）：数据中台/内容中心/系统配置
  // 布局本身不加载工作空间清单，这里按需拉一次（与 WorkspaceBoundary 同口径的幂等拉取）。
  const workspaces = useWorkspaceStore(s => s.workspaces);
  const wsLoaded = useWorkspaceStore(s => s.loaded);
  const wsLoading = useWorkspaceStore(s => s.loading);
  const currentWorkspaceId = useWorkspaceStore(s => s.currentWorkspaceId);
  const loadWorkspaces = useWorkspaceStore(s => s.loadWorkspaces);

  // 模块内还有可进项就不需要兜底，也就不需要工作空间清单
  const needsFallback = enabled && menuAccess.ready
    && firstAllowedMenuPath(items, menuAccess.allowed, toMenuKey) === null;

  useEffect(() => {
    if (needsFallback && !wsLoaded && !wsLoading) void loadWorkspaces();
  }, [needsFallback, wsLoaded, wsLoading, loadWorkspaces]);

  // 落点用的工作空间：当前路由的空间优先（人在 /ws/9 就别把他送回别的空间），否则当前/默认空间
  const workspaceId = useMemo(() => {
    const fromRoute = Number(params.workspaceId);
    if (fromRoute && workspaces.some(w => w.id === fromRoute)) return fromRoute;
    if (workspaces.some(w => w.id === currentWorkspaceId)) return currentWorkspaceId;
    return workspaces.find(w => w.user_default)?.id ?? workspaces[0]?.id ?? null;
  }, [params.workspaceId, workspaces, currentWorkspaceId]);

  const globalFallback = useMemo(() => resolveGlobalMenuFallback({
    allowed: menuAccess.allowed,
    workspaceId,
    // 未就绪时不能当"没有工作空间"处理，否则会把人错落到后面的模块/首页
    workspacePending: !wsLoaded,
  }), [menuAccess, workspaceId, wsLoaded]);

  return useMemo(() => {
    if (!enabled) return { state: 'allow' } as const;
    return resolveMenuGuard({
      ready: menuAccess.ready,
      pathname,
      rootPath,
      items,
      allowed: menuAccess.allowed,
      toMenuKey,
      noAccessPath,
      globalFallback,
    });
  }, [enabled, menuAccess, pathname, rootPath, items, toMenuKey, noAccessPath, globalFallback]);
}
