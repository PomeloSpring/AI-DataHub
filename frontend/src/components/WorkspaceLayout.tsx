import { useState, useEffect, useMemo } from 'react';
import { useNavigate, useLocation, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  MessageSquare, LogOut, Menu, ChevronLeft, ChevronRight, X, ChevronDown, Palette, Folder,
  UserCircle, Brain, Check, ArrowRight, Clock, Archive, ChartNoAxesCombined, Trash2, Compass,
  Boxes, Database, BookOpen, Wrench,
} from 'lucide-react';
import * as LucideIcons from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Avatar, AvatarFallback } from '@/components/ui/avatar';
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger, DropdownMenuSeparator
} from '@/components/ui/dropdown-menu';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { ScrollArea } from '@/components/ui/scroll-area';
import { useAuthStore } from '../stores/authStore';
import { useThemeStore, applyTheme } from '../stores/themeStore';
import { useBrandStore } from '../stores/brandStore';
import { DEFAULT_APP_NAME } from '@/lib/brand';
import BrandLogo from './BrandLogo';
import { useWorkspaceStore, type Workspace } from '../stores/workspaceStore';
import { useMenuAccess } from '../hooks/useMenuAccess';
import { useModuleMenuGuard } from '../hooks/useModuleMenuGuard';
import ModuleMenuOutlet from './ModuleMenuOutlet';
import { SidebarMenuSkeleton } from './SidebarMenuSkeleton';
import { pruneEmptySections } from '@/lib/menuUtils';
import SectionSwitcher from './SectionSwitcher';
import ReleaseNotesButton from './ReleaseNotesButton';
import { CHAT_HEADER_SLOT_ID } from './chat/StudioSurfaceEntry';
import { TOUR, navTour } from '@/lib/onboarding/guides';
import { useGuideStore } from '@/stores/guideStore';
import { WorkspaceDeleteDialog } from './WorkspaceDeleteDialog';
import { workspaceLandingPath } from './WorkspaceRoute';
import ThemeMenuItems from './ThemeMenuItems';
import LanguageMenu from './LanguageMenu';
import ProfileDialog from './ProfileDialog';
import MemoryDialog from './MemoryDialog';
import { useChatModeStore } from '../stores/chatModeStore';

/** 将路由 key 转换为 menu_key: '/ws/3/chat' → 'workspace:chat' */
export function toMenuKey(routeKey: string): string {
  return `workspace:${routeKey.split('/').pop()}`;
}

/**
 * 工作空间侧栏完整清单（守卫按它判「当前路径命中哪个菜单项」与「第一个可进项」）。
 *
 * 导出供 `lib/menuRegistry` 的漂移用例锁定：顺序 / 路由 / menu_key 必须与全局落点清单
 * 逐项一致，否则「模块零权限时落到有权限清单第一个」会把人送进不存在的落点。
 */
export function workspaceMenuItems(
  workspaceId: string | number | undefined,
  tMenu: (key: string) => string,
) {
  return [
    { section: tMenu('section.analytics') },
    // 侧栏顺序随 master「默认页改智能问数」：chat 居首（与 adh_menu_registry sort 同批）
    { key: `/ws/${workspaceId}/chat`, icon: MessageSquare, label: tMenu('workspace.chat') },
    { key: `/ws/${workspaceId}/dashboards`, icon: ChartNoAxesCombined, label: tMenu('workspace.dashboards') },
    { key: `/ws/${workspaceId}/reports`, icon: Folder, label: tMenu('workspace.reports') },
    /* 决策建议不在工作空间侧栏单独占一项（2026-11-12 拍板）：不是每个问题都需要决策，
       把它做成一级入口会暗示“每轮都该看建议”。消费入口仍是 Chat 建议卡、看板控件
       与通知里的实例链接；/ws/:id/decisions 路由保留（那些链接的落地面，菜单码
       workspace:decisions 同步下架，见 decision_tree_migration.sql）。配置面在数据中台。 */
    { section: tMenu('section.cloud') },
    { key: `/ws/${workspaceId}/assets`, icon: Archive, label: tMenu('workspace.assets') },
    { section: tMenu('section.automation') },
    { key: `/ws/${workspaceId}/scheduled`, icon: Clock, label: tMenu('workspace.scheduled') },
  ];
}

/**
 * Studio 模式的侧栏清单：系统能力五项（看板 / 数据集 / 语义资产 / 知识库 / 技能）。
 *
 * 与问数侧栏的区别不只是内容 —— Studio 是**开发模式**，所以：
 * - 每一项带**显式 `menuKey`**，直接复用该系统能力**已有的菜单登记**
 *   （`data:ontology` / `system:dashboards` / `data:datasets` / `system:knowledge-base` /
 *   `system:skills`）。不另立 `studio:*` 菜单、不新增权限点：能不能进 Studio 只看
 *   有没有 Studio AS-BOT 额外授权（由 Chat 的模式切换器判定），进去能看到哪几项
 *   完全由「角色权限 → 系统能力菜单」这套既有映射决定。
 * - 它们都落在同一个 Chat 路由上，用 `toMenuKey` 从路由派生会全部变成 `workspace:chat`，
 *   既显隐不准也无法区分高亮，所以必须显式给 menuKey。
 * - 显隐 = `menuAccess.allowed(menuKey)`，与其它菜单同一真值源
 *   （`/roles/current/permissions` 下发的 menus，主码路 ∪ 归属路）。
 * - 不进 `lib/menuRegistry` 的全局落点清单：落点守卫按路由判，而 Studio 五项共用
 *   Chat 路由，拿它们当落点会把人送进同一个页。
 *
 * 「语义资产」是唯一带 `menuPrefixes`（前缀显隐）的一项（用户 2026-12-12 口径）：它把
 * 本体 + 指标 + 维度三类语义口径资产归到一项，面板内按子类型切换、各按自己的码裁决。
 * 2026-12-24 本体平台独立一级模块后：菜单真值已迁到 `ontology:*`（metrics/glossary/tags/
 * graph/evolution 均改挂 ontology:*，见 docker/mysql/ontology_platform_menu_migration.sql），
 * 显隐改为 `prefixAllowed('ontology:')` —— 不再用 `allowed('data:metrics')` 并集（旧菜单行
 * 已 is_active=0，拿旧码当第二真值源会变成双口径）。
 * **`menuKey: 'data:ontology'` 保留**：它是 Studio capability 标识（studio_panels.CAPABILITIES
 * 的字典键 + chatModeStore.capability 存量会话值），不是菜单真值 —— 双身份，勿当飘移修掉。
 */
export function studioMenuItems(workspaceId: string | number | undefined, tMenu: (key: string) => string) {
  const chatPath = `/ws/${workspaceId}/chat`;
  return [
    { section: tMenu('section.studioCapabilities') },
    { key: chatPath, menuKey: 'system:dashboards', icon: ChartNoAxesCombined, label: tMenu('studio.dashboards') },
    { key: chatPath, menuKey: 'data:datasets', icon: Database, label: tMenu('studio.datasets') },
    // 排在「数据集」之下（用户口径）；menuPrefixes = ontology:* 任一可见即渲染这一项
    {
      key: chatPath, menuKey: 'data:ontology', menuPrefixes: ['ontology:'],
      icon: Boxes, label: tMenu('studio.semantic'),
    },
    { key: chatPath, menuKey: 'system:knowledge-base', icon: BookOpen, label: tMenu('studio.knowledge') },
    { key: chatPath, menuKey: 'system:skills', icon: Wrench, label: tMenu('studio.skills') },
  ];
}

// ── Workspace Selector (sidebar-embedded) ─────────────────────────

/** 下拉项: 显示用 name, 默认工作空间不给删(仅可删自建空间) */
export function WorkspaceMenuItem({ ws, isCurrent, onSwitch, onAskDelete }: {
  ws: Workspace; isCurrent: boolean; onSwitch: () => void; onAskDelete: () => void;
}) {
  const { t } = useTranslation('workspace');
  return (
    <DropdownMenuItem onClick={onSwitch} className="flex items-center gap-2">
      <span>{ws.icon}</span>
      <div className="flex-1 min-w-0">
        <div className="truncate">{ws.name}</div>
        {ws.description && (
          <div className="text-xs text-muted-foreground truncate">{ws.description}</div>
        )}
      </div>
      {isCurrent && <Check className="h-4 w-4 shrink-0 text-primary" />}
      {ws.is_default ? (
        <span
          title={t('selector.defaultNoDelete')}
          className="shrink-0 text-[10px] px-1.5 py-0.5 rounded border border-border text-muted-foreground"
        >
          {t('selector.defaultBadge')}
        </span>
      ) : (
        <button
          type="button"
          aria-label={t('selector.deleteAria', { name: ws.name })}
          title={t('selector.deleteTitle')}
          onPointerDown={e => e.preventDefault()}
          onClick={e => { e.preventDefault(); e.stopPropagation(); onAskDelete(); }}
          className="shrink-0 p-1 rounded text-muted-foreground/60 hover:text-destructive hover:bg-destructive/10 transition-colors"
        >
          <Trash2 className="h-3.5 w-3.5" />
        </button>
      )}
    </DropdownMenuItem>
  );
}

function WorkspaceSelectorSidebar({ collapsed, module = 'workspace' }: { collapsed: boolean; module?: 'workspace' | 'ask' }) {
  const { t } = useTranslation('workspace');
  const { workspaces, currentWorkspaceId, loaded, setWorkspace, loadWorkspaces } = useWorkspaceStore();
  const navigate = useNavigate();
  const { workspaceId } = useParams();

  useEffect(() => {
    if (!useWorkspaceStore.getState().loaded) void loadWorkspaces();
  }, []);

  // Sync URL workspaceId to store
  useEffect(() => {
    if (workspaceId) {
      const id = Number(workspaceId);
      if (id && id !== currentWorkspaceId) {
        setWorkspace(id);
      }
    }
  }, [workspaceId]);

  const currentWs = workspaces.find(w => w.id === currentWorkspaceId);

  const handleSwitch = (ws: Workspace) => {
    setWorkspace(ws.id);
    // 切空间 = 进入另一个工作空间，落它的默认页（与登录/模块切换同一口径，现 = 智能问数）
    navigate(module === 'workspace' ? workspaceLandingPath(ws.id) : `/${module}/${ws.id}`);
  };

  // 「新建工作空间」入口按产品决策暂不开放（一个账号一个默认工作空间够用）：
  //   后端 POST /api/workspaces 与配额治理照旧存在，这里不挂入口；需要时去掉注释即可恢复。

  // 删除工作空间(仅自建空间): 确认框内先拉影响清单再让人确认（见 WorkspaceDeleteDialog）
  const [deleteTarget, setDeleteTarget] = useState<Workspace | null>(null);
  const afterWorkspaceDeleted = async (deletedId: number) => {
    const wasCurrent = deletedId === currentWorkspaceId;
    await loadWorkspaces();
    if (!wasCurrent) return;
    // 删的是当前正在用的空间 → 落回默认工作空间，不留空白路由（落点与登录/模块切换同一口径）
    const next = useWorkspaceStore.getState().getDefaultWorkspaceId();
    if (next) {
      setWorkspace(next);
      navigate(module === 'workspace' ? workspaceLandingPath(next) : `/${module}/${next}`);
    } else {
      navigate('/dashboards');
    }
  };
  const deleteDialog = (
    <WorkspaceDeleteDialog
      workspace={deleteTarget} open={!!deleteTarget}
      onOpenChange={open => { if (!open) setDeleteTarget(null); }}
      onDeleted={afterWorkspaceDeleted}
    />
  );

  // 只有一个工作空间时不挂这个下拉（2026-11-12 拍板）：新建入口按产品决策不开放，
  //   一个账号一个默认空间，这里既无可选项也无可切换目标，摆着就是“点了只看到自己”
  //   的空承诺（与「决策建议不占一级入口」同口径）。出现第二个空间（自建/区域分域）
  //   自动回来；删除自建空间的入口在系统配置「工作空间管理」共用同一个确认框，
  //   不会因为收起而丢能力。上面的 loadWorkspaces / URL 同步必须照常跑（路由与
  //   currentWorkspaceId 依赖它），所以判定放在 hooks 之后。
  if (loaded && workspaces.length <= 1) return null;

  if (collapsed) {
    return (
      <>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button aria-label={t('shell.switchAria')} data-tour={TOUR.wsSelector} className="w-full flex items-center justify-center py-3 hover:bg-sidebar-accent/50 transition-colors">
              <span className="text-lg">{currentWs?.icon || '📊'}</span>
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent side="right" align="start" className="w-56">
            {workspaces.map(ws => (
              <WorkspaceMenuItem
                key={ws.id} ws={ws} isCurrent={ws.id === currentWorkspaceId}
                onSwitch={() => handleSwitch(ws)} onAskDelete={() => setDeleteTarget(ws)}
              />
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
        {deleteDialog}
      </>
    );
  }

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <button aria-label={t('shell.switchAria')} data-tour={TOUR.wsSelector} className={`w-full min-w-0 flex items-center gap-2 px-3 py-2 hover:bg-muted/50 transition-colors ${module === 'workspace' ? 'border-b border-sidebar-border' : 'rounded-md'}`}>
            <span className="text-lg flex-shrink-0">{currentWs?.icon || '📊'}</span>
            <div className="flex-1 min-w-0 text-left">
              <div className="text-sm font-medium truncate text-sidebar-foreground">
                {currentWs?.name || t('shell.selectPlaceholder')}
              </div>
            </div>
            <ChevronDown className="h-3.5 w-3.5 flex-shrink-0 text-sidebar-foreground/50" />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent side="right" align="start" className="w-56">
          {workspaces.map(ws => (
            <WorkspaceMenuItem
              key={ws.id} ws={ws} isCurrent={ws.id === currentWorkspaceId}
              onSwitch={() => handleSwitch(ws)} onAskDelete={() => setDeleteTarget(ws)}
            />
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
      {deleteDialog}
    </>
  );
}

// ── Workspace Layout ──────────────────────────────────────────────

export default function WorkspaceLayout({ module = 'workspace' }: { module?: 'workspace' | 'ask' }) {
  const { t } = useTranslation('workspace');
  const { t: tMenu } = useTranslation('menu');
  const independent = module !== 'workspace';
  const [collapsed, setCollapsed] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  // 个人设置走弹窗（不 navigate）：整页跳 /profile 会把手头的问数会话/看板换掉
  const [profileOpen, setProfileOpen] = useState(false);
  // 我的记忆同口径
  const [memoryOpen, setMemoryOpen] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const { workspaceId } = useParams();
  const { user, logout } = useAuthStore();
  const { theme } = useThemeStore();
  const { brand, fetchBrand } = useBrandStore();
  const startGuide = useGuideStore(s => s.startGuide);

  useEffect(() => { applyTheme(theme); }, [theme]);
  useEffect(() => {
    fetchBrand();
  }, [fetchBrand]);
  useEffect(() => { setMobileMenuOpen(false); }, [location.pathname]);

  // 菜单可见性按权限码裁决（与 SystemLayout/DataPlatformLayout 同口径）
  // 「云空间」段的资产清单同样参与菜单配置（菜单登记 workspace:assets ↔ asset:read，
  // 默认已授给全部生效角色，管理员可按角色收回）——旧「恒可见」例外（产品决策 2026-10）
  // 已随本轮改名废除，否则角色页出现“该配的看不到”的空承诺。
  // 数据看板入口同口径（workspace:dashboards ↔ dashboard:read），内容级可见性仍由
  // adh_role_dashboard_access 在数据层 fail-closed 裁决。一级分组下无可访问项时不渲染分组标题。
  // 权限清单未就绪时不渲染真实菜单（isMenuAllowed 未加载时 fail-open，
  // 会把无权限的分组先画出来再抽走 → 菜单闪一下消失），改为同高骨架
  const menuAccess = useMenuAccess();
  // 当前是不是 Studio（额外授权）模式 —— 由 Chat 页的切换器写入，这里只读不重算
  const { studioMode, capability, setCapability } = useChatModeStore();
  // 菜单文案多语言：label 在渲染期从 menu 语言包取（切语言即时重渲染）。
  // key 与 adh_menu_registry.menu_key 一一对应（冒号落点号，见 i18n.menuI18nKey）；
  // 显隐反查仍用原 menu_key（toMenuKey + 权限码口径不动）。
  const tMenuFn = tMenu as unknown as (key: string) => string;
  // 落点守卫恒用**路由**侧栏：它按路由判「当前路径命中哪个菜单项」与「第一个可进项」，
  // 与模式无关；Studio 五项共用 Chat 路由，不能拿来当落点。
  const routeMenuItems = useMemo(() => workspaceMenuItems(workspaceId, tMenuFn), [tMenuFn, workspaceId]);
  // 侧栏渲染按模式：Studio 换成系统能力五项（显隐走各自显式 menuKey）。
  // 完整菜单清单（守卫按它判「当前路径命中哪个菜单项」与「第一个可进项」），
  // 渲染用的 menuItems 再按权限过滤 —— 守卫不能只看过滤后的清单，否则无权限页无从判被拒。
  const allMenuItems = useMemo(
    () => (studioMode ? studioMenuItems(workspaceId, tMenuFn) : routeMenuItems),
    [studioMode, routeMenuItems, tMenuFn, workspaceId],
  );
  const menuItems = menuAccess.ready ? pruneEmptySections(
    allMenuItems.filter(item => {
      if (!('key' in item)) return true;
      // `menuPrefixes` = 该项按菜单码前缀显隐（任一前缀下有可见菜单即渲染）——
      // 「语义资产」用 ['ontology:'] 覆盖 ontology:modeling/metrics/glossary/tags/... 全部语义资产菜单。
      const prefixes = (item as any).menuPrefixes as string[] | undefined;
      if (prefixes?.length) return prefixes.some(p => menuAccess.prefixAllowed(p));
      // `menuKeys` = 该项由多个菜单码共同决定显隐（任一可见即渲染）
      const unionKeys = (item as any).menuKeys as string[] | undefined;
      if (unionKeys?.length) return unionKeys.some(k => menuAccess.allowed(k));
      return menuAccess.allowed((item as any).menuKey ?? toMenuKey((item as any).key));
    })
  ) : [];
  // 工作空间根(/ws/:id)与无权限菜单页落到侧栏顺序里第一个可进项（不再写死跳 chat）。
  // ask 独立模式（/ask/:id）不归菜单裁决：它只有 chat/profile/memory，不走守卫。
  // Studio 模式同样不归它裁决：Studio 的准入是「有没有 Studio AS-BOT 授权」，
  // 而侧栏那五项各自按系统能力菜单显隐；再拿路由侧栏判一遍，会把只有系统能力菜单
  // （没有 workspace:* 菜单）的角色从 Chat 页赶走 —— 那正是他们该待的地方。
  const guard = useModuleMenuGuard({
    items: routeMenuItems,
    toMenuKey,
    rootPath: workspaceId ? `/ws/${workspaceId}` : undefined,
    enabled: module === 'workspace' && !studioMode,
  });

  const currentPath = location.pathname;
  // 顶栏左侧过去只在独立模块下才填内容：看板详情这类自带页头的子页，顶栏空成一条白带，
  // 与页头叠起来就是“两条光秃秃的横杠”。补当前菜单面包屑（图标 + 名称）。
  // 只在菜单**子路径**上出现（key + '/'）：菜单根页侧栏已高亮，再写一遍只是噪声。
  const currentMenu = menuItems.find(m => 'key' in m && currentPath.startsWith(`${(m as any).key}/`)) as
    { label: string; icon: typeof Clock } | undefined;

  const handleNavigate = (path: string) => {
    navigate(path);
    setMobileMenuOpen(false);
  };

  return (
    <div className="flex h-screen overflow-hidden">
      {/* Desktop Sidebar */}
      {!independent && <div className={`hidden lg:flex flex-col min-h-0 bg-sidebar border-r border-sidebar-border transition-all duration-200 ${collapsed ? 'w-[64px]' : 'w-[220px]'}`}>
        {/* Logo */}
        <div className="h-12 flex items-center justify-center border-b border-sidebar-border gap-1.5">
          <BrandLogo brand={brand} size={collapsed ? 20 : 24} />
          {!collapsed && brand.show_text && (
            <span className="font-bold text-xl text-sidebar-foreground truncate">{brand.app_name || DEFAULT_APP_NAME}</span>
          )}
        </div>

        {/* Workspace Selector */}
        <WorkspaceSelectorSidebar collapsed={collapsed} />

        {/* Menu — min-h-0 allows flex child to shrink below content size, enabling scroll */}
        <div className="flex-1 min-h-0 overflow-hidden">
          <ScrollArea className="h-full py-2">
          <nav className="space-y-1 px-2" role="navigation" aria-label={t('shell.navAria')}>
            {/* Static menu items */}
            {!menuAccess.ready && <SidebarMenuSkeleton rows={6} collapsed={collapsed} />}
            {menuItems.map((item, idx) => {
              if ('section' in item) {
                if (!item.section) return <div key={idx} className="my-2 mx-2 border-t border-sidebar-border" />;
                if (collapsed) return <div key={idx} className="my-2 mx-2 border-t border-sidebar-border" />;
                return (
                  <div key={idx} className="px-3 pt-5 pb-1.5">
                    <span className="text-sm font-medium uppercase tracking-[0.08em] text-sidebar-foreground/50">{item.section}</span>
                  </div>
                );
              }
              const Icon = item.icon!;
              // Studio 项带显式 menuKey：五项共用 Chat 路由，高亮只能按当前选中的能力判
              const itemMenuKey = (item as any).menuKey as string | undefined;
              const isActive = itemMenuKey
                ? capability === itemMenuKey
                : currentPath === item.key || currentPath.startsWith(item.key + '/');
              return (
                <Tooltip key={itemMenuKey ?? item.key} delayDuration={0}>
                  <TooltipTrigger asChild>
                    <button
                      onClick={() => {
                        if (itemMenuKey) { setCapability(itemMenuKey); navigate(item.key!); }
                        else handleNavigate(item.key!);
                      }}
                      data-tour={itemMenuKey ? undefined : navTour('ws', item.key!)}
                      className={`w-full flex items-center gap-3 px-3 py-2 rounded-lg text-sm transition-colors duration-200
                        ${isActive
                          ? 'bg-primary text-primary-foreground font-medium'
                          : 'text-sidebar-foreground/70 hover:bg-sidebar-accent hover:text-sidebar-foreground'
                        } ${collapsed ? 'justify-center' : ''}`}
                    >
                      <Icon className="h-4 w-4 flex-shrink-0" />
                      {!collapsed && <span className="truncate">{item.label}</span>}
                    </button>
                  </TooltipTrigger>
                  {collapsed && <TooltipContent side="right">{item.label}</TooltipContent>}
                </Tooltip>
              );
            })}
          </nav>
        </ScrollArea>
        </div>

        {/* Bottom Navigation — module switching moved to header (see SectionSwitcher) */}
        <div className="p-2 border-t border-sidebar-border">
          <Button
            variant="ghost"
            size="sm"
            className="w-full justify-center text-sidebar-foreground/70 hover:text-sidebar-foreground"
            onClick={() => setCollapsed(!collapsed)}
          >
            {collapsed ? <ChevronRight className="h-4 w-4" /> : <ChevronLeft className="h-4 w-4" />}
          </Button>
        </div>
      </div>}

      {/* Mobile Menu Overlay */}
      {!independent && mobileMenuOpen && (
        <div className="fixed inset-0 z-50 lg:hidden">
          <div className="absolute inset-0 bg-black/50" onClick={() => setMobileMenuOpen(false)} />
          <div className="relative w-[280px] h-full bg-sidebar border-r border-sidebar-border flex flex-col min-h-0">
            <div className="h-12 flex items-center justify-between px-4 border-b border-sidebar-border">
              <span className="font-bold text-lg text-sidebar-foreground">{brand.app_name || DEFAULT_APP_NAME}</span>
              <Button variant="ghost" size="sm" className="h-9 w-9 p-0" onClick={() => setMobileMenuOpen(false)}>
                <X className="h-5 w-5" />
              </Button>
            </div>
            <div className="flex-1 min-h-0 overflow-hidden">
            <ScrollArea className="h-full py-3">
              <nav className="space-y-1 px-3">
                {!menuAccess.ready && <SidebarMenuSkeleton rows={6} />}
                {menuItems.map((item, idx) => {
                  if ('section' in item) {
                    if (!item.section) return <div key={idx} className="my-2 border-t border-sidebar-border" />;
                    return (
                      <div key={idx} className="px-4 pt-5 pb-1.5">
                        <span className="text-sm font-semibold text-sidebar-foreground/60">{item.section}</span>
                      </div>
                    );
                  }
                  const Icon = item.icon!;
                  const itemMenuKey = (item as any).menuKey as string | undefined;
                  const isActive = itemMenuKey
                    ? capability === itemMenuKey
                    : currentPath === item.key;
                  return (
                    <button
                      key={itemMenuKey ?? item.key}
                      onClick={() => {
                        if (itemMenuKey) { setCapability(itemMenuKey); navigate(item.key!); setMobileMenuOpen(false); }
                        else handleNavigate(item.key!);
                      }}
                      className={`w-full flex items-center gap-3 px-4 py-3 rounded-md text-sm min-h-[44px]
                        ${isActive
                          ? 'bg-sidebar-accent text-sidebar-accent-foreground font-medium'
                          : 'text-sidebar-foreground/70 hover:bg-sidebar-accent/50 hover:text-sidebar-foreground'
                        }`}
                    >
                      <Icon className="h-5 w-5 flex-shrink-0" />
                      <span>{item.label}</span>
                    </button>
                  );
                })}
                {user?.role === 'admin' && (
                  <button
                    onClick={() => handleNavigate('/system')}
                    className="w-full flex items-center gap-3 px-4 py-3 rounded-md text-sm text-sidebar-foreground/70 hover:bg-sidebar-accent/50"
                  >
                    <LucideIcons.Settings className="h-5 w-5 flex-shrink-0" />
                    <span>{t('shell.systemConfig')}</span>
                    <ArrowRight className="h-4 w-4 ml-auto opacity-50" />
                  </button>
                )}
              </nav>
            </ScrollArea>
            </div>
            {/* User info */}
            <div className="p-4 border-t border-sidebar-border">
              <div className="flex items-center gap-3">
                <Avatar className="h-8 w-8">
                  <AvatarFallback className="text-sm">{user?.username?.charAt(0)?.toUpperCase() || 'U'}</AvatarFallback>
                </Avatar>
                <div className="flex-1 min-w-0">
                  <div className="text-sm font-medium truncate">{user?.username}</div>
                  <div className="text-xs text-muted-foreground">{user?.role}</div>
                </div>
                <Button variant="ghost" size="sm" className="h-9 w-9 p-0" onClick={() => { logout(); navigate('/login'); }}>
                  <LogOut className="h-4 w-4" />
                </Button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Main area */}
      <div className="min-w-0 flex-1 flex flex-col overflow-hidden">
        <header className="h-12 flex items-center justify-between px-4 border-b border-border bg-card flex-shrink-0">
          <div className="flex min-w-0 items-center gap-2">
            {!independent && <Button variant="ghost" size="sm" className="lg:hidden h-9 w-9 p-0" onClick={() => setMobileMenuOpen(true)}><Menu className="h-5 w-5" /></Button>}
            {independent && <>
              <span className="hidden shrink-0 font-semibold sm:inline">{brand.app_name || DEFAULT_APP_NAME}</span>
              <span className="hidden text-muted-foreground sm:inline">/</span>
              <span className="shrink-0 text-sm font-medium">{t('shell.title')}</span>
              <div className="min-w-0 max-w-56"><WorkspaceSelectorSidebar collapsed={false} module={module} /></div>
            </>}
            {!independent && currentMenu && <>
              {/* 子路径顶栏与「数据看板」列表页页头同一格式（同一 lockup：徽标 + gap-2.5 + text-lg 半粗），
                  图标仍取菜单注册表（与侧栏同源），不另画一套；徽标走主题变量，9 套主题下都成立。
                  （用户拍板：面包屑小字版太单薄，两级页面标题要同构） */}
              <span className="flex shrink-0 items-center gap-2.5">
                <span aria-hidden className="grid h-8 w-8 shrink-0 place-items-center rounded-lg bg-primary/10 text-primary ring-1 ring-primary/20">
                  <currentMenu.icon className="h-4 w-4" />
                </span>
                <span className="shrink-0 text-lg font-semibold tracking-tight">{currentMenu.label}</span>
              </span>
            </>}
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {/* Chat 会话表面（Studio）切换入口的挂载槽：`contents` 让空槽不占 flex 间距，
                Chat 页有内容时 portal 进来才成为一个按钮。判据只在 Chat 一处算（见
                components/chat/StudioSurfaceEntry），shell 不自己判断谁是 Studio 表面。 */}
            <div className="contents" id={CHAT_HEADER_SLOT_ID} />

            {/* 版本公告: 与模块切换器左侧常驻(三套布局同口径) */}
            <ReleaseNotesButton />

            {/* Module switcher — 工作空间 / 数据中台 / 系统配置 */}
            <SectionSwitcher current={module} />

            {/* Theme selector */}
            <DropdownMenu>
              <Tooltip>
                <TooltipTrigger asChild>
                  <DropdownMenuTrigger asChild>
                    <Button variant="ghost" size="sm" className="h-9 w-9 p-0" aria-label={t('shell.themeAria')} data-tour={TOUR.headerTheme}>
                      <Palette className="h-4 w-4" />
                    </Button>
                  </DropdownMenuTrigger>
                </TooltipTrigger>
                <TooltipContent>{t('shell.themeTooltip')}</TooltipContent>
              </Tooltip>
              <DropdownMenuContent align="end" className="w-48">
                <ThemeMenuItems />
              </DropdownMenuContent>
            </DropdownMenu>

            {/* 语言切换：顶栏常驻（用户拍板 2026-11-14 从用户下拉移入），与主题按钮并排 */}
            <LanguageMenu />

            {/* User menu */}
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <button aria-label={t('shell.userMenuAria')} data-tour={TOUR.headerUser} className="flex items-center gap-2 px-2 py-1.5 rounded-md hover:bg-muted transition-colors min-h-[36px]">
                  <Avatar className="h-6 w-6">
                    <AvatarFallback className="text-xs">{user?.username?.charAt(0)?.toUpperCase() || 'U'}</AvatarFallback>
                  </Avatar>
                  <span className="text-sm font-medium hidden sm:inline">{user?.username}</span>
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                {/* 手动重看入口: 不受 guide:all 静音影响, 永远可用 */}
                <DropdownMenuItem onClick={() => startGuide('welcome')}>
                  <Compass className="h-4 w-4 mr-2" />
                  {t('shell.user.guide')}
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => setProfileOpen(true)}>
                  <UserCircle className="h-4 w-4 mr-2" />
                  {t('shell.user.profile')}
                </DropdownMenuItem>
                {/* 记忆入口: AI 在对话里说"已记住"后, 用户必须能在**同一场景**核对/删除,
                    而不是只能去系统配置页或手输 URL —— 开弹窗，当前页面不被换掉 */}
                <DropdownMenuItem onClick={() => setMemoryOpen(true)}>
                  <Brain className="h-4 w-4 mr-2" />
                  {t('shell.user.memory')}
                </DropdownMenuItem>
                <DropdownMenuSeparator />
                <DropdownMenuItem onClick={() => { logout(); navigate('/login'); }}>
                  <LogOut className="h-4 w-4 mr-2" />
                  {t('shell.user.logout')}
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </header>
        {/* relative 与 SystemLayout 同口径：页面内 position:absolute 且祖先链无定位元素的后代
            （如 sr-only 标签）以 ICB 为包含块，会越过本口的裁剪把文档撑高 —— 表现为整个系统页面被滚动。 */}
        <main className="relative min-h-0 min-w-0 flex-1 overflow-auto bg-background">
          <ModuleMenuOutlet verdict={guard} />
        </main>
      </div>
      <ProfileDialog open={profileOpen} onOpenChange={setProfileOpen} />
      <MemoryDialog open={memoryOpen} onOpenChange={setMemoryOpen} />
    </div>
  );
}
