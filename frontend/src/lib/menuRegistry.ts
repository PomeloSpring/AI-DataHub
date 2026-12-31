/**
 * 全局菜单落点清单（menu_key → 路由），按**导航顺序**排列。
 *
 * 用途：用户跳进一个自己**没有任何菜单权限**的模块时（侧栏全空、接口全 403），
 * 守卫不能把人关在空白布局里，也不该一律打回首页 —— 落到「用户有权限的菜单清单里的
 * 第一个」，让人落在自己真正能用的页面上。
 *
 * 顺序口径与模块内守卫一致：**侧栏渲染顺序**（= adh_menu_registry.sort），模块之间按
 * 模块切换器的顺序（工作空间 → 数据中台 → 本体平台 → 内容中心 → 系统配置）。
 * **不得**用后端 `/roles/current/permissions` 的 menus 数组顺序 —— 它是 `sorted()` 的字母序
 * （content:* 永远排在 data:* 前），拿它当「第一个」等于随机落点。
 *
 * 清单必须与四套 Layout 的侧栏项**逐项一致**（顺序 / menu_key / 路由 / hidden），
 * 由各 Layout 的菜单显隐用例锁定（见 `components/__tests__/*MenuFilter.test.tsx`），
 * 漂移即红 —— 少登记一项 = 该菜单永远当不了落点；多登记一项 = 可能把人送进无权限页。
 */

/** 工作空间路由的 id 占位符（落点时用当前/默认工作空间 id 替换） */
export const WORKSPACE_ID_PLACEHOLDER = '{workspaceId}';

export interface GlobalMenuEntry {
  /** 菜单登记键（adh_menu_registry.menu_key） */
  menuKey: string;
  /** 落地路由；工作空间项带 {@link WORKSPACE_ID_PLACEHOLDER} 占位 */
  path: string;
  /** 侧栏不渲染的菜单项：不作为落地候选（看不见的页不该当落点） */
  hidden?: boolean;
}

/** 工作空间侧栏顺序：智能问数 → 数据看板 → 报告中心 → 资产清单 → 任务调度 */
export const WORKSPACE_MENU_ENTRIES: readonly GlobalMenuEntry[] = [
  { menuKey: 'workspace:chat', path: `/ws/${WORKSPACE_ID_PLACEHOLDER}/chat` },
  { menuKey: 'workspace:dashboards', path: `/ws/${WORKSPACE_ID_PLACEHOLDER}/dashboards` },
  { menuKey: 'workspace:reports', path: `/ws/${WORKSPACE_ID_PLACEHOLDER}/reports` },
  { menuKey: 'workspace:assets', path: `/ws/${WORKSPACE_ID_PLACEHOLDER}/assets` },
  { menuKey: 'workspace:scheduled', path: `/ws/${WORKSPACE_ID_PLACEHOLDER}/scheduled` },
];

/** 数据中台侧栏顺序（与 DataPlatformLayout 的 DATA_PLATFORM_MENU_ITEMS 逐项一致） */
export const DATA_MENU_ENTRIES: readonly GlobalMenuEntry[] = [
  { menuKey: 'data:datasources', path: '/data/datasources' },
  { menuKey: 'data:tables', path: '/data/tables' },
  { menuKey: 'data:playground', path: '/data/playground' },
  { menuKey: 'data:datasets', path: '/data/datasets' },
  { menuKey: 'data:scenario', path: '/data/scenario' },
  { menuKey: 'data:decisions', path: '/data/decisions' },
  { menuKey: 'data:sensitive', path: '/data/sensitive' },
  { menuKey: 'data:rls', path: '/data/rls' },
  { menuKey: 'data:quality', path: '/data/quality' },
  { menuKey: 'data:quality/rules', path: '/data/quality/rules' },
  { menuKey: 'data:lineage', path: '/data/lineage' },
  { menuKey: 'data:standards', path: '/data/standards' },
  { menuKey: 'data:sync', path: '/data/sync' },
  { menuKey: 'data:sync/logs', path: '/data/sync/logs' },
  { menuKey: 'data:udfs', path: '/data/udfs' },
];

/**
 * 本体平台侧栏顺序（与 pages/catalog/OntologyLayout 的 ONTOLOGY_MENU_ITEMS 逐项一致）。
 * 菜单/权限真值见 docker/mysql/ontology_platform_menu_migration.sql：
 * 本体建模段 modeling→graph；语义层段 metrics→glossary→tags；治理段 health→evolution。
 */
export const ONTOLOGY_MENU_ENTRIES: readonly GlobalMenuEntry[] = [
  { menuKey: 'ontology:modeling', path: '/ontology/modeling' },
  { menuKey: 'ontology:graph', path: '/ontology/graph' },
  { menuKey: 'ontology:metrics', path: '/ontology/metrics' },
  { menuKey: 'ontology:glossary', path: '/ontology/glossary' },
  { menuKey: 'ontology:tags', path: '/ontology/tags' },
  { menuKey: 'ontology:health', path: '/ontology/health' },
  { menuKey: 'ontology:evolution', path: '/ontology/evolution' },
];

/** 内容中心侧栏顺序（menu_key 逐字登记，不从路由派生，见 ContentLayout 的注释） */
export const CONTENT_MENU_ENTRIES: readonly GlobalMenuEntry[] = [
  { menuKey: 'content:drafts', path: '/content/drafts' },
  { menuKey: 'content:manage', path: '/content/manage' },
  { menuKey: 'content:taxonomy', path: '/content/taxonomy' },
  { menuKey: 'content:kb-docs', path: '/content/kb-docs' },
];

/** 系统配置侧栏顺序；config-versions 侧栏不渲染（hidden），不作落点 */
export const SYSTEM_MENU_ENTRIES: readonly GlobalMenuEntry[] = [
  { menuKey: 'system:models', path: '/system/models' },
  { menuKey: 'system:mcp', path: '/system/mcp' },
  { menuKey: 'system:as-bots', path: '/system/as-bots' },
  { menuKey: 'system:skills', path: '/system/skills' },
  { menuKey: 'system:config-versions', path: '/system/config-versions', hidden: true },
  { menuKey: 'system:knowledge-base', path: '/system/knowledge-base' },
  { menuKey: 'system:dashboards', path: '/system/dashboards' },
  { menuKey: 'system:vis-library', path: '/system/vis-library' },
  { menuKey: 'system:i18n', path: '/system/i18n' },
  { menuKey: 'system:report-templates', path: '/system/report-templates' },
  { menuKey: 'system:notification-channels', path: '/system/notification-channels' },
  { menuKey: 'system:embeds', path: '/system/embeds' },
  { menuKey: 'system:users', path: '/system/users' },
  { menuKey: 'system:workspaces', path: '/system/workspaces' },
  { menuKey: 'system:roles', path: '/system/roles' },
  { menuKey: 'system:audit', path: '/system/audit' },
  { menuKey: 'system:monitoring', path: '/system/monitoring' },
  { menuKey: 'system:task-monitor', path: '/system/task-monitor' },
  { menuKey: 'system:sandbox', path: '/system/sandbox' },
  { menuKey: 'system:observability', path: '/system/observability' },
  { menuKey: 'system:eval', path: '/system/eval' },
  { menuKey: 'system:release-notes', path: '/system/release-notes' },
  { menuKey: 'system:settings', path: '/system/settings' },
];

/**
 * 非 admin 角色允许进入的系统配置子路由白名单（SystemLayout 侧栏过滤/路由守卫与 SectionSwitcher 共用）。
 * 注意：仅表示「非 admin 可进」，菜单是否可见仍须 `menuAccess.allowed(menuKey)` 按权限码反查放行。
 */
export const NON_ADMIN_SYSTEM_ROUTES: readonly string[] = ['/system/embeds', '/system/i18n'];

/** 非 admin 是否能看到「系统配置」一级模块入口：白名单内任一路由对应的菜单项有权限即可 */
export function hasNonAdminSystemEntry(allowed: (menuKey: string) => boolean): boolean {
  return NON_ADMIN_SYSTEM_ROUTES.some(path => {
    const entry = SYSTEM_MENU_ENTRIES.find(e => e.path === path);
    return entry ? allowed(entry.menuKey) : false;
  });
}

/** 跨模块的完整顺序：工作空间 → 数据中台 → 本体平台 → 内容中心 → 系统配置 */
export const GLOBAL_MENU_ENTRIES: readonly GlobalMenuEntry[] = [
  ...WORKSPACE_MENU_ENTRIES,
  ...DATA_MENU_ENTRIES,
  ...ONTOLOGY_MENU_ENTRIES,
  ...CONTENT_MENU_ENTRIES,
  ...SYSTEM_MENU_ENTRIES,
];

export type GlobalMenuFallback =
  /** 落到清单里第一个有权限的菜单项 */
  | { state: 'path'; path: string }
  /** 第一个可进项需要工作空间 id，而工作空间清单还没就绪 —— 先等，不得改落到别处 */
  | { state: 'pending' }
  /** 整个清单里一个可进项都没有（角色未授任何菜单） */
  | { state: 'none' };

/**
 * 「用户有权限的菜单清单里的第一个」对应的落地路由。
 *
 * @param allowed 菜单显隐裁决（与侧栏同一口径 `menuAccess.allowed`，不另造第二套判断）
 * @param workspaceId 当前/默认工作空间 id；未知时传 null
 * @param workspacePending 工作空间清单是否仍未就绪（未加载/加载中）
 */
export function resolveGlobalMenuFallback(opts: {
  allowed: (menuKey: string) => boolean;
  workspaceId?: number | null;
  workspacePending?: boolean;
  entries?: readonly GlobalMenuEntry[];
}): GlobalMenuFallback {
  const { allowed, workspaceId = null, workspacePending = false, entries = GLOBAL_MENU_ENTRIES } = opts;
  for (const entry of entries) {
    if (entry.hidden) continue;
    if (!allowed(entry.menuKey)) continue;
    if (entry.path.includes(WORKSPACE_ID_PLACEHOLDER)) {
      // 清单未就绪就等：此刻判「没有工作空间」会把人错落到后面的模块/首页
      if (workspacePending) return { state: 'pending' };
      // 已就绪且确无可用工作空间 → 这个菜单项落不了地，取下一个可进项
      if (!workspaceId) continue;
      return { state: 'path', path: entry.path.replace(WORKSPACE_ID_PLACEHOLDER, String(workspaceId)) };
    }
    return { state: 'path', path: entry.path };
  }
  return { state: 'none' };
}
