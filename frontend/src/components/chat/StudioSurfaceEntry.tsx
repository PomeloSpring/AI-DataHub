/**
 * Studio 会话表面的独立切换入口（顶栏公告旁）。
 *
 * 为什么单独一个入口（用户拍板 2026-12-24）：Chat 页内的胶囊组是**换领域助手**
 * （问数 / 运营管理 / …，同一会话表面、同一套外壳），而 Studio 是**另一种会话表面**
 * ——暗色外壳、`/` 换能力面板、`@` 换目标域、历史按表面分作用域。把两类东西放进
 * 同一个切换器，用户会以为"Studio 也只是另一个助手"，点进去发现界面整个变了。
 * 所以 Studio 摘出来挂到全局顶栏（与版本公告并排），语义上是"换一面"，不是"换个人"。
 *
 * 渲染位置由 Chat 页决定（portal 到顶栏槽位）：判据 `chat_surface` 的唯一算点在
 * Chat 的 `modeTabs`/`studioEntry`，这里只做呈现 —— 不在 shell 里再算一遍"谁是 Studio"，
 * 否则两处判定必然漂移（与 chatModeStore 同一教训）。
 */
import { useTranslation } from 'react-i18next';
import { Wrench } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip';

/** 顶栏右侧的挂载槽 id（WorkspaceLayout 与本文件共用，避免两处各写字符串）。 */
export const CHAT_HEADER_SLOT_ID = 'ws-header-chat-surface-slot';

export interface StudioEntryInfo {
  key: string;
  label: string;
  hint: string;
}

export default function StudioSurfaceEntry({
  entry, active, onSwitch,
}: {
  entry: StudioEntryInfo;
  active: boolean;
  onSwitch: () => void;
}) {
  const { t } = useTranslation('chat');
  // 自带 TooltipProvider：本组件会被 portal 到外壳顶栏，不应把“外层恰好有 provider”
  // 当成前提（provider 缺失时 Radix 直接抛错，整个 Chat 白屏）；与 main.tsx 全局那层
  // 都是无参 provider，嵌套不改变延迟行为。
  return (
    <TooltipProvider>
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          role="button"
          aria-pressed={active}
          data-studio-entry="true"
          data-studio-active={active ? '1' : '0'}
          onClick={onSwitch}
          className={`h-9 shrink-0 gap-1.5 rounded-full px-3 text-xs font-medium transition-all duration-200 active:scale-[0.97] motion-reduce:transition-none motion-reduce:active:scale-100 ${
            // 选中只可能发生在 Studio 暗色外壳下，色调与 Chat 的模式徽标同口径（amber-400）；
            // 本站从不挂 `dark` 类，不得写 `dark:` 变体（ThemeSafeGuard 护栏）。
            active
              ? 'bg-amber-500/15 text-amber-400 ring-1 ring-amber-500/40'
              : 'text-muted-foreground hover:bg-muted hover:text-foreground'
          }`}
        >
          {/* 图标随表面切换转回正位（未进 Studio 时斜放 = “另一个工具面”的视觉提示） */}
          <Wrench className={`h-4 w-4 transition-transform duration-300 motion-reduce:transition-none ${active ? 'rotate-0' : '-rotate-12'}`} />
          <span className="hidden sm:inline">{entry.label}</span>
          {/* 选中态小圆点：暗色/亮色主题下都比"字变亮"更可靠（不靠单一线索） */}
          <span aria-hidden
            className={`h-1.5 w-1.5 rounded-full transition-all duration-300 motion-reduce:transition-none ${
              active ? 'scale-100 bg-amber-500' : 'scale-0 bg-transparent'
            }`} />
        </Button>
      </TooltipTrigger>
      <TooltipContent>
        {active ? t('page.studioEntry.exitHint') : t('page.studioEntry.enterHint', { name: entry.label })}
      </TooltipContent>
    </Tooltip>
    </TooltipProvider>
  );
}
