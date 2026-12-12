/**
 * ThinkingBlock — Collapsible model reasoning display.
 *
 * Shows the LLM's chain-of-thought inline within assistant messages.
 * 默认折叠(含流式期间),仅显缩略预览与状态;用户可手动展开。
 *
 * 配色只用语义令牌(border-border / bg-muted / text-foreground),与相邻的工具调用行
 * (ToolCallTimeline)同一套语言 —— 不得写死具体色值或依赖 `dark:` 变体:主题切换只改
 * :root/.light/.studio/.tech 类,`dark` 类从未被挂上,写死浅色底会在 Studio 等暗态下
 * 变成「浅底浅字」看不清(用户报障,见 __tests__/ThinkingBlockContrast.test.tsx)。
 */

import { useState, useEffect, useRef } from 'react';
import { ChevronRight, ChevronDown, Brain, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { SlideCollapse } from './chat/StageCard';
import { useEnterClass } from '@/hooks/useMotion';

interface Props {
  content: string;
  isStreaming?: boolean;
}

export default function ThinkingBlock({ content, isStreaming = false }: Props) {
  const { t } = useTranslation('chat');
  // 不默认展开:流式期间也只显示“思考中”状态,避免刷屏
  // 入场 class 由 lib/motion 解析（默认档与历史 animate-stage-in 同源）
  const enter = useEnterClass();
  const [expanded, setExpanded] = useState(false);
  const bodyRef = useRef<HTMLDivElement>(null);

  // Auto-scroll body during streaming
  useEffect(() => {
    if (expanded && isStreaming && bodyRef.current) {
      bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
    }
  }, [content, expanded, isStreaming]);

  if (!content) return null;

  const preview = content.length > 80
    ? content.slice(0, 80).replace(/\n/g, ' ') + '...'
    : content.replace(/\n/g, ' ');

  return (
    <div className={`mb-3 rounded-lg border border-border bg-muted/40 overflow-hidden ${enter}`}>
      {/* Header */}
      <div
        className="flex items-center gap-2 px-3 py-2 cursor-pointer select-none hover:bg-muted/60 transition-colors"
        onClick={() => setExpanded(v => !v)}
      >
        <Brain className="h-3.5 w-3.5 text-purple-500 shrink-0" />
        <span className="text-xs font-medium text-foreground shrink-0">
          {t('thinking.title')}
        </span>
        {isStreaming && (
          <span className="flex items-center gap-1 text-xs text-muted-foreground shrink-0">
            <Loader2 className="h-3 w-3 animate-spin" />{t('thinking.streaming')}
          </span>
        )}
        {!expanded && (
          <span className="text-xs text-muted-foreground truncate flex-1 min-w-0">
            {preview}
          </span>
        )}
        <span className="text-muted-foreground shrink-0">
          {expanded
            ? <ChevronDown className="h-3.5 w-3.5" />
            : <ChevronRight className="h-3.5 w-3.5" />
          }
        </span>
      </div>

      {/* Body — 滑动展开的限高窗口(内联 style 保证生效), 思考内容再长也不撑高外层 */}
      <SlideCollapse open={expanded}>
        <div
          ref={bodyRef}
          className="px-3 pb-3"
          style={{ maxHeight: 240, overflowY: 'auto' }}
        >
          <div className="pl-4 border-l-2 border-border text-xs text-foreground/90 leading-relaxed whitespace-pre-wrap break-words">
            {content}
          </div>
        </div>
      </SlideCollapse>
    </div>
  );
}
