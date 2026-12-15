import { useEffect } from 'react';
import { Button } from '@/components/ui/button';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import BotAvatar from './chat/BotAvatar';
import { useAsBotStore } from '../stores/asBotStore';
import { useTranslation } from 'react-i18next';

/**
 * AS-BOT header button — 在 SectionSwitcher 左侧显示.
 *
 * 只给**被授权 Studio（系统能力）**的用户：侧边 bot 就是为系统能力而用的，
 * 未授权不渲染入口（同时后端按显式 key fail-closed 复核，两条路都不存在
 * “静默回退成问数 bot”）。判据加载失败同样不渲染，但会 toast 告知原因。
 */
export default function AsBotButton() {
  const { t } = useTranslation('ui');
  const { panelOpen, togglePanel, studioAccess, loadStudioAccess } = useAsBotStore();

  useEffect(() => { void loadStudioAccess(); }, []);

  if (studioAccess !== true) return null;

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          variant="ghost"
          size="sm"
          className={`h-9 w-9 p-0 relative ${panelOpen ? 'bg-primary/10 text-primary' : ''}`}
          onClick={togglePanel}
          aria-label={t("k_7c11c1b2ad")}
        >
          <BotAvatar size={22} active={panelOpen} />
        </Button>
      </TooltipTrigger>
      <TooltipContent>{t("k_7c11c1b2ad")}</TooltipContent>
    </Tooltip>
  );
}
