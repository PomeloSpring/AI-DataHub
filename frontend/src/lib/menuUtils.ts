/**
 * 菜单渲染工具: 按权限过滤后, 一级分组(section 标题)下没有任何可见菜单项时
 * 不渲染该标题("没有菜单权限就不要有一级菜单")。
 */

interface MenuItemLike {
  section?: string;
  key?: string;
}

export function pruneEmptySections<T extends MenuItemLike>(items: T[]): T[] {
  const out: T[] = [];
  let pendingSection: T | null = null;
  let buffer: T[] = [];
  const flush = () => {
    if (buffer.length > 0) {
      if (pendingSection) out.push(pendingSection);
      out.push(...buffer);
    }
    pendingSection = null;
    buffer = [];
  };
  for (const it of items) {
    if ('section' in it && it.section !== undefined) {
      flush();
      pendingSection = it;
    } else {
      buffer.push(it);
    }
  }
  flush();
  return out;
}

/**
 * 菜单权限守卫：模块落地 + 无权限菜单页的收口（四套 Layout 共用同一口径）。
 *
 * 背景：模块根路由曾写死跳某个子页（/data → /data/datasources、/system → /system/models、
 * /ws/:id → chat），角色没有该菜单权限时会被带进一个侧栏无入口、接口 403 的空壳页。
 * 守卫按**侧栏渲染顺序**挑第一个有权限的菜单项做落点 —— 该顺序与 adh_menu_registry.sort
 * 逐项一致，也就是用户在侧栏看到的第一项（后端 /roles/current/permissions 的 menus 是
 * 字母序，不能拿来当"第一个"）。
 *
 * 判定（显隐仍走 menuAccess.allowed，不另造第二套判断）：
 * - 权限清单未就绪 → loading：既不跳也不放行，避免把无权限页先画出来再抽走；
 * - 当前路径是模块根 → 跳第一个可进项；
 * - 当前路径命中某个已登记菜单项、但该项无权限（手输 URL / 旧书签）→ 跳第一个可进项；
 * - 当前路径不命中任何菜单项（详情页 / 个人设置 / 大屏等未登记路由）→ 放行；
 * - 该模块一个可进项都没有 → 落到「用户有权限的菜单清单里的第一个」（跨模块，顺序与路由见
 *   lib/menuRegistry.ts）；整个清单都空（角色未授任何菜单）才跳 noAccessPath（首页）。
 *   工作空间清单未就绪而第一个可进项需要工作空间 id 时回 loading 等它，不改落到别处。
 */
import type { GlobalMenuFallback } from './menuRegistry';
export interface GuardMenuItem {
  /** 侧栏路由路径（菜单项的落地地址） */
  key?: string;
  /** 菜单登记键（adh_menu_registry.menu_key）；缺省时由 toMenuKey(key) 派生 */
  menu?: string;
  /** 侧栏不渲染的菜单项：不作为落地候选，但直接访问仍按权限裁决 */
  hidden?: boolean;
}

export type MenuGuardVerdict =
  | { state: 'loading' }
  | { state: 'allow' }
  | { state: 'redirect'; to: string };

/** 第一个可进菜单项的路径（侧栏顺序，跳过 hidden 与分组标题） */
export function firstAllowedMenuPath<T extends GuardMenuItem>(
  items: readonly T[],
  allowed: (menuKey: string) => boolean,
  toMenuKey: (routeKey: string) => string,
): string | null {
  for (const it of items) {
    if (!it.key || it.hidden) continue;
    if (allowed(it.menu ?? toMenuKey(it.key))) return it.key;
  }
  return null;
}

/** 当前路径命中的菜单项（最长前缀；父子菜单同时命中时取更深的那条） */
export function matchMenuItem<T extends GuardMenuItem>(
  items: readonly T[],
  pathname: string,
): T | null {
  let hit: T | null = null;
  for (const it of items) {
    if (!it.key) continue;
    if (pathname === it.key || pathname.startsWith(`${it.key}/`)) {
      if (!hit || it.key.length > (hit.key?.length ?? 0)) hit = it;
    }
  }
  return hit;
}

export function resolveMenuGuard<T extends GuardMenuItem>(opts: {
  ready: boolean;
  pathname: string;
  /** 模块根路径（index 路由）；缺省表示不判根 */
  rootPath?: string;
  items: readonly T[];
  allowed: (menuKey: string) => boolean;
  toMenuKey: (routeKey: string) => string;
  /** 整个菜单清单里一个可进项都没有时的去向（首页） */
  noAccessPath: string;
  /** 模块内一个可进项都没有时的跨模块兜底（用户有权限的菜单清单里第一个） */
  globalFallback?: GlobalMenuFallback;
}): MenuGuardVerdict {
  const { ready, pathname, rootPath, items, allowed, toMenuKey, noAccessPath, globalFallback } = opts;
  if (!ready) return { state: 'loading' };
  const isRoot = !!rootPath && (pathname === rootPath || pathname === `${rootPath}/`);
  const hit = matchMenuItem(items, pathname);
  const denied = !!hit && !allowed(hit.menu ?? toMenuKey(hit.key as string));
  // 未命中任何菜单项 = 未登记路由（详情页/个人设置等），不在守卫职责内
  if (!isRoot && !denied) return { state: 'allow' };
  // 模块内还有可进项 → 优先落模块内第一项（不把人从当前模块赶走）
  const inModule = firstAllowedMenuPath(items, allowed, toMenuKey);
  if (inModule) {
    // 落点就是当前路径时放行（理论上不会发生：落点必有权限，而当前路径要么是根要么被拒），防死循环
    return inModule === pathname ? { state: 'allow' } : { state: 'redirect', to: inModule };
  }
  // 模块零权限 → 跨模块兜底：用户有权限的菜单清单里第一个
  if (globalFallback?.state === 'pending') return { state: 'loading' };
  const to = globalFallback?.state === 'path' ? globalFallback.path : noAccessPath;
  if (to === pathname) return { state: 'allow' };
  return { state: 'redirect', to };
}
