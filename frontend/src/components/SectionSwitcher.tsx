import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { LayoutGrid, Folder, Database, Settings, Check, House, Newspaper, Boxes } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem,
  DropdownMenuTrigger, DropdownMenuLabel, DropdownMenuSeparator,
} from '@/components/ui/dropdown-menu';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { useAuthStore } from '../stores/authStore';
import { useWorkspaceStore } from '../stores/workspaceStore';
import { useMenuAccess } from '../hooks/useMenuAccess';
import { hasNonAdminSystemEntry } from '@/lib/menuRegistry';
import { workspaceLandingPath } from './WorkspaceRoute';
import { TOUR } from '@/lib/onboarding/guides';

export type SectionId = 'home' | 'content' | 'workspace' | 'data' | 'ontology' | 'system' | 'ask';

interface SectionSwitcherProps {
  /** Currently active section — used to highlight the matching item. */
  current: SectionId;
}

/**
 * Header-level module switcher.
 *
 * Provides a single dropdown button that navigates between the top-level
 * sections of the app: workspace (工作空间), data platform (数据中台),
 * ontology platform (本体平台) and system config (系统配置). Replaces the previous
 * bottom-of-sidebar switcher so users can jump between sections without
 * reaching for the sidebar footer.
 */
export default function SectionSwitcher({ current }: SectionSwitcherProps) {
  const navigate = useNavigate();
  const { t } = useTranslation('menu');
  const { user } = useAuthStore();
  const { getDefaultWorkspaceId } = useWorkspaceStore();

  const goWorkspace = () => {
    // 工作空间落点口径与登录落地同源（默认页 = 智能问数）
    navigate(workspaceLandingPath(getDefaultWorkspaceId()));
  };
  const goContent = () => navigate('/content');
  const goData = () => navigate('/data');
  const goOntology = () => navigate('/ontology');
  const goSystem = () => navigate('/system');

  const isAdmin = user?.role === 'admin';
  // 模块级一级入口按权限显隐: 模块内没有任何可见菜单就不提供入口。
  // 「数据看板」不再是独立模块——已收进工作空间侧栏(日常消费入口, 对所有登录用户恒可见,
  //  不参与权限码显隐; 看板内容级可见性由 adh_role_dashboard_access 在数据层裁决)。
  // 订阅 store 且未就绪时不给入口: 否则会把无权限模块先列出来再抽走(闪现)
  const menuAccess = useMenuAccess();
  const showWorkspace = menuAccess.ready && menuAccess.prefixAllowed('workspace:');
  const showData = menuAccess.ready && menuAccess.prefixAllowed('data:');
  // 本体平台（独立一级模块，2026-12-24）：入口按 ontology:* 菜单码反查，与其它模块同口径。
  // metrics/glossary/tags/graph/evolution 已并入 ontology:*，不再看 data:metrics 等旧码。
  const showOntology = menuAccess.ready && menuAccess.prefixAllowed('ontology:');
  // 内容中心: 只做内容创作/审核/发布, 入口按权限码反查(无任何 content: 菜单可看就不给
  // 入口), 与其它模块同口径——不在这里硬编码"恒可见"。资讯门户是另一个模块。
  const showContent = menuAccess.ready && menuAccess.prefixAllowed('content:');

  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="sm" className="h-9 w-9 p-0" aria-label={t("switcher.trigger")} data-tour={TOUR.headerModuleSwitcher}>
              <LayoutGrid className="h-4 w-4" />
            </Button>
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent>{t("switcher.trigger")}</TooltipContent>
      </Tooltip>
      <DropdownMenuContent align="end" className="w-52">
        <DropdownMenuLabel className="text-xs font-medium text-muted-foreground">
          {t("switcher.label")}
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        <DropdownMenuItem onClick={() => navigate('/home')} className={`flex items-center gap-2 ${current === 'home' ? 'bg-accent' : ''}`}>
          <House className="h-4 w-4" /><span className="flex-1">{t("switcher.home")}</span>{current === 'home' && <Check className="h-4 w-4 text-primary" />}
        </DropdownMenuItem>
        {showWorkspace && <DropdownMenuItem
          onClick={goWorkspace}
          className={`flex items-center gap-2 ${current === 'workspace' ? 'bg-accent' : ''}`}
        >
          <Folder className="h-4 w-4" />
          <span className="flex-1">{t("switcher.workspace")}</span>
          {current === 'workspace' && <Check className="h-4 w-4 text-primary" />}
        </DropdownMenuItem>}
        {showData && <DropdownMenuItem
          onClick={goData}
          className={`flex items-center gap-2 ${current === 'data' ? 'bg-accent' : ''}`}
        >
          <Database className="h-4 w-4" />
          <span className="flex-1">{t("switcher.data")}</span>
          {current === 'data' && <Check className="h-4 w-4 text-primary" />}
        </DropdownMenuItem>}
        {showOntology && <DropdownMenuItem
          onClick={goOntology}
          className={`flex items-center gap-2 ${current === 'ontology' ? 'bg-accent' : ''}`}
        >
          <Boxes className="h-4 w-4" />
          <span className="flex-1">{t("switcher.ontology")}</span>
          {current === 'ontology' && <Check className="h-4 w-4 text-primary" />}
        </DropdownMenuItem>}
        {showContent && <DropdownMenuItem
          onClick={goContent}
          className={`flex items-center gap-2 ${current === 'content' ? 'bg-accent' : ''}`}
        >
          <Newspaper className="h-4 w-4" />
          <span className="flex-1">{t("switcher.content")}</span>
          {current === 'content' && <Check className="h-4 w-4 text-primary" />}
        </DropdownMenuItem>}
        {menuAccess.ready && (isAdmin || hasNonAdminSystemEntry(menuAccess.allowed)) && (
          <DropdownMenuItem
            onClick={goSystem}
            className={`flex items-center gap-2 ${current === 'system' ? 'bg-accent' : ''}`}
          >
            <Settings className="h-4 w-4" />
            <span className="flex-1">{t("switcher.system")}</span>
            {current === 'system' && <Check className="h-4 w-4 text-primary" />}
          </DropdownMenuItem>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
