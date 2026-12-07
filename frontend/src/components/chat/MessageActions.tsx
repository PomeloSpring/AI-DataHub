/**
 * 消息操作行（参照千问网页端）：复制 / 复制为Markdown + 赞踩 + 更多（转文档编辑、存为报告草稿）。
 *
 * 布局约束：一条回答只有**一行操作**且全部左靠（不得“图标在左、反馈在右”分两端，
 * 也不得另起一行）；不是每轮都有的入口（转文档编辑需有正文、存为报告需服务端判 reportable）
 * 一律收进 `⋯` 菜单，不进主行。
 *
 * 两种复制形态语义不同，必须分开给：
 * - 复制为Markdown：模型原始输出（粘到文档/代码库里仍是原文）；
 * - 复制：用户读到的纯文本（去掉标记语法，图表等特殊块给可读占位）。
 * 默认点击复制图标走"复制"（多数人要的），下拉里再给 Markdown 形态。
 *
 * 只做展示与剪贴板/文档动作，不碰取数与权限：正文本来就已在页面上呈现。
 */
import { useState } from 'react';
import {
  Check, ChevronDown, Copy, FileBarChart, FileText, Loader2, MoreHorizontal,
  SquarePen, ThumbsDown, ThumbsUp, Workflow,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { toast } from '@/lib/toast';
import { copyPlainText } from '@/lib/clipboard';
import { markdownToPlainText } from '@/lib/markdownText';
import type { ChatDoc } from '@/stores/chatStore';

interface Props {
  /** 回答正文（markdown 原样） */
  markdown: string;
  /** 助手回答才可转文档；用户气泡只给复制 */
  allowDoc?: boolean;
  doc?: ChatDoc | null;
  /** 正在生成文档（转文档编辑的落库请求进行中） */
  docBusy?: boolean;
  /** 流式进行中不给操作：内容还没定稿，复制出去是半截答案 */
  disabled?: boolean;
  onCreateDoc?: () => void;
  onOpenDoc?: () => void;
  /** 赞踩（结果准确?）：与复制同一行；value 有值时展示当前选择，并允许撤回/改判 */
  feedback?: {
    value?: 'up' | 'down';
    onUp: () => void;
    onDown: () => void;
    /** 撤回已提交的反馈（不传则菜单里不出现该入口） */
    onWithdraw?: () => void;
  };
  /** 存为报告：只在服务端判定本轮 reportable 时给，且收进「更多」菜单 */
  report?: { busy?: boolean; onSave: () => void; label?: string };
  /**
   * 总结为分析场景：只要这一轮有答案就给（服务端自己判能不能总结），
   * 同样收进「更多」菜单 —— 主行只留确定会出现的复制与赞踩。
   */
  scene?: { busy?: boolean; onSave: () => void };
}

const ICON_BTN = 'h-7 w-7 p-0 text-muted-foreground hover:text-foreground';

export default function MessageActions({
  markdown, allowDoc = false, doc, docBusy = false, disabled = false, onCreateDoc, onOpenDoc,
  feedback, report, scene,
}: Props) {
  const { t } = useTranslation(['chat', 'common']);
  const [copied, setCopied] = useState<'plain' | 'md' | ''>('');
  const hasText = !!markdown.trim();

  const flash = (kind: 'plain' | 'md') => {
    setCopied(kind);
    window.setTimeout(() => setCopied(prev => (prev === kind ? '' : prev)), 1500);
  };

  const doCopy = async (kind: 'plain' | 'md') => {
    if (!hasText || disabled) return;
    const payload = kind === 'md' ? markdown : markdownToPlainText(markdown);
    if (!payload.trim()) {
      // 特殊块之外的正文为空（如整条只有一个看板设计卡片）：说清楚没什么可复制，
      // 而不是"已复制"却剪贴板是空的
      toast.info(t('messageActions.noText'));
      return;
    }
    try {
      await copyPlainText(payload);
      flash(kind);
      toast.success(kind === 'md' ? t('messageActions.copiedMd') : t('common:action.copied'));
    } catch (e: any) {
      toast.error(e?.message || t('messageActions.copyFailed'));
    }
  };

  return (
    <div className="flex flex-wrap items-center gap-1 mt-2">
      <div className="flex items-center rounded-md border border-transparent hover:border-border/60 hover:bg-muted transition-colors">
        <Button
          variant="ghost" size="sm" className={`${ICON_BTN} rounded-r-none`}
          disabled={!hasText || disabled}
          aria-label={t('messageActions.copyAria')}
          title={disabled ? t('messageActions.copyDisabledTitle') : t('common:action.copy')}
          onClick={() => { void doCopy('plain'); }}
        >
          {copied === 'plain' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
        </Button>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="ghost" size="sm" className={`${ICON_BTN} w-5 rounded-l-none`}
              disabled={!hasText || disabled}
              aria-label={t('messageActions.copyModeAria')}
              title={disabled ? t('messageActions.copyDisabledTitle') : t('messageActions.copyModeAria')}
            >
              <ChevronDown className="h-3 w-3" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start" className="w-40">
            <DropdownMenuItem onClick={() => { void doCopy('md'); }}>
              <FileText className="mr-2 h-4 w-4" />
              {t('messageActions.copyMd')}
            </DropdownMenuItem>
            <DropdownMenuItem onClick={() => { void doCopy('plain'); }}>
              <Copy className="mr-2 h-4 w-4" />
              {t('common:action.copy')}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      {/* 赞踩与复制同一行（不分两端）：点踩不是打分，是打开归因区的入口。
          已反馈不是死标注：菜单里能撤回，也能改判（改成点赞 / 重新填写点踩归因），
          否则用户误点一次就只能背着这条反馈走到底。 */}
      {feedback && (feedback.value ? (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="ghost" size="sm"
              className="h-7 px-1.5 text-xs text-muted-foreground gap-1"
              aria-label={t('messageActions.feedbackEditAria')}
              title={t('messageActions.feedbackEditTitle')}
              disabled={disabled}
            >
              <span>{feedback.value === 'up' ? t('messageActions.feedbackUp') : t('messageActions.feedbackDown')}</span>
              <ChevronDown className="h-3 w-3" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start" className="w-48">
            {feedback.value === 'up' ? (
              <DropdownMenuItem onClick={feedback.onDown}>
                <ThumbsDown className="mr-2 h-4 w-4" />
                {t('messageActions.switchToDown')}
              </DropdownMenuItem>
            ) : (
              <DropdownMenuItem onClick={feedback.onUp}>
                <ThumbsUp className="mr-2 h-4 w-4" />
                {t('messageActions.switchToUp')}
              </DropdownMenuItem>
            )}
            {feedback.onWithdraw && (
              <DropdownMenuItem onClick={feedback.onWithdraw}>
                {t('messageActions.withdrawFeedback')}
              </DropdownMenuItem>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      ) : (
        <>
          <Button variant="ghost" size="sm" className={ICON_BTN}
            aria-label={t('messageActions.feedbackUpTitle')}
            title={t('messageActions.feedbackUpTitle')}
            disabled={disabled}
            onClick={feedback.onUp}
          >
            <ThumbsUp className="h-3.5 w-3.5" />
          </Button>
          <Button variant="ghost" size="sm" className={ICON_BTN}
            aria-label={t('messageActions.feedbackDownTitle')}
            title={t('messageActions.feedbackDownTitle')}
            disabled={disabled}
            onClick={feedback.onDown}
          >
            <ThumbsDown className="h-3.5 w-3.5" />
          </Button>
        </>
      ))}

      {(allowDoc || report || scene) && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="sm" className={`${ICON_BTN} rounded-md`}
              disabled={disabled || docBusy}
              aria-label={t('messageActions.moreAria')}
              title={disabled ? t('messageActions.moreDisabledTitle') : t('common:action.more')}
            >
              {docBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <MoreHorizontal className="h-3.5 w-3.5" />}
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start" className="w-40">
            {allowDoc && (doc ? (
              <DropdownMenuItem onClick={onOpenDoc}>
                <SquarePen className="mr-2 h-4 w-4" />
                {t('messageActions.continueDoc')}
              </DropdownMenuItem>
            ) : (
              <DropdownMenuItem onClick={onCreateDoc}>
                <SquarePen className="mr-2 h-4 w-4" />
                {t('messageActions.toDoc')}
              </DropdownMenuItem>
            ))}
            {/* 只有真产出过数据/分析的回合才给（服务端 reportable 判定）：
                纯问答/系统操作确认不是报告，不进菜单（否则报告中心会堆满无意义条目）。
                菜单文案跟服务端分段语义对齐：这里只生成会话内草稿，归档才进报告中心。 */}
            {report && (
              <DropdownMenuItem disabled={report.busy} onClick={report.onSave}>
                {report.busy
                  ? <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                  : <FileBarChart className="mr-2 h-4 w-4" />}
                {report.label || t('messageActions.saveReportDraft')}
              </DropdownMenuItem>
            )}
            {/* 总结为分析场景：草稿由服务端跑一次无工具回合产出（不写库），
                用户在编辑器里确认内容与可见范围后自己保存。 */}
            {scene && (
              <DropdownMenuItem disabled={scene.busy} onClick={scene.onSave}>
                {scene.busy
                  ? <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                  : <Workflow className="mr-2 h-4 w-4" />}
                {t('messageActions.saveSceneDraft')}
              </DropdownMenuItem>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}
