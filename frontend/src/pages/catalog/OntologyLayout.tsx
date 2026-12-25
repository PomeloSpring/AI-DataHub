import { useState, useEffect } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import {
  LogOut, Menu, Palette, UserCircle, X, ChevronLeft, ChevronRight,
  Activity, Brain, Boxes, Network, BookOpen, Tags, BarChart3, Compass, Lock
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Avatar, AvatarFallback } from '@/components/ui/avatar';
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger
} from '@/components/ui/dropdown-menu';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { ScrollArea } from '@/components/ui/scroll-area';
import { useAuthStore } from '@/stores/authStore';
import { useThemeStore, applyTheme } from '@/stores/themeStore';
import { useBrandStore } from '@/stores/brandStore';
import BrandLogo from '@/components/BrandLogo';
import SectionSwitcher from '@/components/SectionSwitcher';
import ReleaseNotesButton from '@/components/ReleaseNotesButton';
import { TOUR } from '@/lib/onboarding/guides';
import { useGuideStore } from '@/stores/guideStore';
import AsBotButton from '@/components/AsBotButton';
import AsBotPanel from '@/components/asbot/AsBotPanel';
import { useMenuAccess } from '@/hooks/useMenuAccess';
import { useModuleMenuGuard } from '@/hooks/useModuleMenuGuard';
import ModuleMenuOutlet from '@/components/ModuleMenuOutlet';
import { SidebarMenuSkeleton } from '@/components/SidebarMenuSkeleton';
import { pruneEmptySections } from '@/lib/menuUtils';
import ThemeMenuItems from '@/components/ThemeMenuItems';
import LanguageMenu from '@/components/LanguageMenu';
import ProfileDialog from '@/components/ProfileDialog';
import MemoryDialog from '@/components/MemoryDialog';
import { useTranslation } from 'react-i18next';

/** 将路由 key 转换为 menu_key: '/ontology/modeling' → 'ontology:modeling' */
export function toMenuKey(routeKey: string): string {
  return routeKey.replace('/ontology/', 'ontology:').replace(/^\//, '');
}

/**
 * 本体平台侧栏（一级模块）：`labelKey` / `section` 都是 menu 语言包的 key。
 * key 与 adh_menu_registry.menu_key 逐字对应（见 docker/mysql/ontology_platform_menu_migration.sql）；
 * 显隐一律走 `menuAccess.allowed(toMenuKey(path))`（权限码反查，不另造判断）。
 *
 * 导出供 `lib/menuRegistry` 的漂移用例锁定：顺序 / 路由 / menu_key 必须与全局落点清单逐项一致。
 *
 * 注意：「建模体检」(ontology:health) 的菜单主码是 ontology:read（与「本体建模」同码）——
 * 它是只读页签，权限点挂 ontology:modeling 组，不另立无接口绑定的空码。
 */
export const ONTOLOGY_MENU_ITEMS = [
  { section: 'section.ontologyModeling' },
  { key: '/ontology/modeling', icon: Boxes, labelKey: 'ontology.modeling' },
  { key: '/ontology/graph', icon: Network, labelKey: 'ontology.graph' },
  { section: 'section.ontologySemantic' },
  { key: '/ontology/metrics', icon: BarChart3, labelKey: 'ontology.metrics' },
  { key: '/ontology/glossary', icon: BookOpen, labelKey: 'ontology.glossary' },
  { key: '/ontology/tags', icon: Tags, labelKey: 'ontology.tags' },
  { section: 'section.ontologyGovernance' },
  { key: '/ontology/health', icon: Activity, labelKey: 'ontology.health' },
  { key: '/ontology/evolution', icon: Brain, labelKey: 'ontology.evolution' },
];

/** 骨架行数 = 菜单项总数（权限未就绪时的占位高度贴近真实菜单上限） */
const MENU_SKELETON_ROWS = ONTOLOGY_MENU_ITEMS.filter(item => 'key' in item).length;

/** 本模块出现需要哪些权限码（零权限面板点名，便于管理员照着授权） */
const REQUIRED_PERM_CODES = [
  'ontology:read', 'graph:read', 'metrics:read', 'glossary:read', 'tags:read', 'evolution:read',
];

export default function OntologyLayout() {
  const { t } = useTranslation('ui');
  const tMenu = useTranslation('menu').t as unknown as (key: string) => string;
  const [collapsed, setCollapsed] = useState(false);
  const menuAccess = useMenuAccess();
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [profileOpen, setProfileOpen] = useState(false);
  const [memoryOpen, setMemoryOpen] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const { user, logout } = useAuthStore();
  const { theme } = useThemeStore();
  const { brand, fetchBrand } = useBrandStore();
  const startGuide = useGuideStore(s => s.startGuide);

  useEffect(() => { applyTheme(theme); }, [theme]);
  useEffect(() => { fetchBrand(); }, [fetchBrand]);
  useEffect(() => { setMobileMenuOpen(false); }, [location.pathname]);

  const currentPath = location.pathname;
  // 按权限过滤菜单; 一级分组下无可访问项时不渲染该分组标题
  // 权限清单未就绪时不渲染真实菜单（isMenuAllowed 未加载时 fail-open 会把
  // 无权限项先画出来再抽走），改为同高骨架
  const visibleMenu = menuAccess.ready ? pruneEmptySections(
    ONTOLOGY_MENU_ITEMS.filter(item => !('key' in item) || menuAccess.allowed(toMenuKey((item as any).key)))
  ) : [];
  // 模块内是否还有任何可进项（ready 之前一律视为未定，交给守卫的 loading）
  const hasModuleMenu = menuAccess.ready
    ? ONTOLOGY_MENU_ITEMS.some(item => 'key' in item && menuAccess.allowed(toMenuKey((item as any).key)))
    : false;
  // 守卫只在「权限未就绪（出骨架）或模块内有可进项（落点/拦无权菜单页）」时启用：
  // 模块零权限时不启用 —— 否则守卫会按跨模块兜底把人悄悄弹到别的模块/首页，
  // 用户看不出是"缺本体平台权限"。改由主区显式提示缺哪些权限码（fail-loud）。
  const guard = useModuleMenuGuard({
    items: ONTOLOGY_MENU_ITEMS,
    toMenuKey,
    rootPath: '/ontology',
    enabled: !menuAccess.ready || hasModuleMenu,
  });
  const moduleTitle = tMenu('switcher.ontology');

  return (
    <div className="flex h-screen overflow-hidden">
      {/* Desktop Sidebar */}
      <div className={`hidden lg:flex flex-col h-full bg-sidebar border-r border-sidebar-border transition-all duration-200 ${collapsed ? 'w-[64px]' : 'w-[220px]'} overflow-hidden`}>
        {/* Logo */}
        <div className="h-12 flex items-center justify-center border-b border-sidebar-border gap-1.5">
          <BrandLogo brand={brand} size={24} />
          {!collapsed && (
            <span className="font-bold text-sm text-sidebar-foreground truncate">{moduleTitle}</span>
          )}
        </div>

        {/* Menu */}
        <div className="flex-1 min-h-0 overflow-hidden">
          <ScrollArea className="h-full py-2">
            <nav className="space-y-1 px-2" role="navigation" aria-label={`${moduleTitle}导航`}>
              {!menuAccess.ready && <SidebarMenuSkeleton rows={MENU_SKELETON_ROWS} collapsed={collapsed} />}
              {visibleMenu.map((item, idx) => {
                if ('section' in item) {
                  if (collapsed) return <div key={idx} className="my-2 mx-2 border-t border-sidebar-border" />;
                  return (
                    <div key={idx} className="px-3 pt-5 pb-1.5">
                      <span className="text-sm font-medium uppercase tracking-[0.08em] text-sidebar-foreground/50">{item.section ? tMenu(item.section) : ''}</span>
                    </div>
                  );
                }
                const Icon = item.icon!;
                const hasDeeperMenuItem = visibleMenu.some(
                  o => 'key' in o && o.key!.startsWith(item.key! + '/') && currentPath.startsWith(o.key!)
                );
                const isActive = currentPath === item.key || (currentPath.startsWith(item.key! + '/') && !hasDeeperMenuItem);
                return (
                  <Tooltip key={item.key} delayDuration={0}>
                    <TooltipTrigger asChild>
                      <button
                        onClick={() => navigate(item.key!)}
                        className={`w-full flex items-center gap-3 px-3 py-2 rounded-lg text-sm transition-colors duration-200
                          ${isActive
                            ? 'bg-primary text-primary-foreground font-medium'
                            : 'text-sidebar-foreground/70 hover:bg-sidebar-accent hover:text-sidebar-foreground'
                          } ${collapsed ? 'justify-center' : ''}`}
                      >
                        <Icon className="h-4 w-4 flex-shrink-0" />
                        {!collapsed && <span className="truncate">{tMenu(item.labelKey)}</span>}
                      </button>
                    </TooltipTrigger>
                    {collapsed && <TooltipContent side="right">{tMenu(item.labelKey)}</TooltipContent>}
                  </Tooltip>
                );
              })}
            </nav>
          </ScrollArea>
        </div>

        {/* Bottom collapse toggle */}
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
      </div>

      {/* Mobile Menu */}
      {mobileMenuOpen && (
        <div className="fixed inset-0 z-50 lg:hidden">
          <div className="absolute inset-0 bg-black/50" onClick={() => setMobileMenuOpen(false)} />
          <div className="relative w-[280px] h-full bg-sidebar border-r border-sidebar-border flex flex-col">
            <div className="h-12 flex items-center justify-between px-4 border-b border-sidebar-border">
              <span className="font-bold text-lg text-sidebar-foreground">{moduleTitle}</span>
              <Button variant="ghost" size="sm" className="h-9 w-9 p-0" onClick={() => setMobileMenuOpen(false)}>
                <X className="h-5 w-5" />
              </Button>
            </div>
            <ScrollArea className="flex-1 py-3">
              <nav className="space-y-1 px-3">
                {!menuAccess.ready && <SidebarMenuSkeleton rows={MENU_SKELETON_ROWS} />}
                {visibleMenu.map((item, idx) => {
                  if ('section' in item) {
                    return (
                      <div key={idx} className="px-4 pt-5 pb-1.5">
                        <span className="text-sm font-medium uppercase tracking-[0.08em] text-sidebar-foreground/50">{item.section ? tMenu(item.section) : ''}</span>
                      </div>
                    );
                  }
                  const Icon = item.icon!;
                  const isActive = currentPath === item.key;
                  return (
                    <button
                      key={item.key}
                      onClick={() => { navigate(item.key!); setMobileMenuOpen(false); }}
                      className={`w-full flex items-center gap-3 px-4 py-3 rounded-md text-sm min-h-[44px]
                        ${isActive
                          ? 'bg-sidebar-accent text-sidebar-accent-foreground font-medium'
                          : 'text-sidebar-foreground/70 hover:bg-sidebar-accent/50 hover:text-sidebar-foreground'
                        }`}
                    >
                      <Icon className="h-5 w-5 flex-shrink-0" />
                      <span>{tMenu(item.labelKey)}</span>
                    </button>
                  );
                })}
              </nav>
            </ScrollArea>
          </div>
        </div>
      )}

      {/* Main area */}
      <div className="flex-1 flex flex-col overflow-hidden">
        <header className="h-12 flex items-center justify-between px-4 border-b border-border bg-card flex-shrink-0">
          <div className="flex items-center gap-2">
            <Button variant="ghost" size="sm" className="lg:hidden h-9 w-9 p-0" onClick={() => setMobileMenuOpen(true)}>
              <Menu className="h-5 w-5" />
            </Button>
          </div>
          <div className="flex items-center gap-2">
            <AsBotButton />
            <ReleaseNotesButton />
            {/* Module switcher — 工作空间 / 数据中台 / 本体平台 / 内容中心 / 系统配置 */}
            <SectionSwitcher current="ontology" />

            <DropdownMenu>
              <Tooltip>
                <TooltipTrigger asChild>
                  <DropdownMenuTrigger asChild>
                    <Button variant="ghost" size="sm" className="h-9 w-9 p-0" aria-label={t("k_297ca007c9")} data-tour={TOUR.headerTheme}>
                      <Palette className="h-4 w-4" />
                    </Button>
                  </DropdownMenuTrigger>
                </TooltipTrigger>
                <TooltipContent>{t("k_297ca007c9")}</TooltipContent>
              </Tooltip>
              <DropdownMenuContent align="end" className="w-48">
                <ThemeMenuItems />
              </DropdownMenuContent>
            </DropdownMenu>
            <LanguageMenu />
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <button aria-label={t("k_a375a2cf71")} data-tour={TOUR.headerUser} className="flex items-center gap-2 px-2 py-1.5 rounded-md hover:bg-muted transition-colors min-h-[36px]">
                  <Avatar className="h-6 w-6">
                    <AvatarFallback className="text-xs">{user?.username?.charAt(0)?.toUpperCase() || 'U'}</AvatarFallback>
                  </Avatar>
                  <span className="text-sm font-medium hidden sm:inline">{user?.username}</span>
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem onClick={() => startGuide('welcome')}>
                  <Compass className="h-4 w-4 mr-2" />
                  {tMenu('userMenu.guide')}
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => setProfileOpen(true)}>
                  <UserCircle className="h-4 w-4 mr-2" />
                  {tMenu('userMenu.profile')}
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => setMemoryOpen(true)}>
                  <Brain className="h-4 w-4 mr-2" />
                  {tMenu('userMenu.memory')}
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => { logout(); navigate('/login'); }}>
                  <LogOut className="h-4 w-4 mr-2" />
                  {tMenu('userMenu.logout')}
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </header>
        {/* min-h-0 / relative 与 DataPlatformLayout 同口径（页内滚动口 + 防止 absolute 后代撑高文档） */}
        <main className="relative min-h-0 flex-1 overflow-auto bg-background p-6">
          {menuAccess.ready && !hasModuleMenu ? (
            <div className="mx-auto max-w-xl rounded-lg border border-destructive/40 bg-destructive/5 p-6" role="alert">
              <div className="flex items-center gap-2 text-destructive">
                <Lock className="h-5 w-5" />
                <h2 className="text-base font-semibold">{tMenu('ontology.noAccessTitle')}</h2>
              </div>
              <p className="mt-2 text-sm text-muted-foreground">{tMenu('ontology.noAccessDesc')}</p>
              <ul className="mt-3 flex flex-wrap gap-2">
                {REQUIRED_PERM_CODES.map(code => (
                  <li key={code} className="rounded bg-muted px-2 py-0.5 font-mono text-xs">{code}</li>
                ))}
              </ul>
            </div>
          ) : (
            <ModuleMenuOutlet verdict={guard} />
          )}
        </main>
      </div>
      <ProfileDialog open={profileOpen} onOpenChange={setProfileOpen} />
      <MemoryDialog open={memoryOpen} onOpenChange={setMemoryOpen} />
      <AsBotPanel />
    </div>
  );
}
