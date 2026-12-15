/**
 * 分析案例入口 —— 回答末尾的 ```cases 块。
 *
 * 模型视情况在回答最后给出「值得继续深挖」的方向，块里只有**能独立发问的完整问句**。
 * 点击把问句填进输入框（不自动发送）：用户能改完再发，也不会被一句没看清的问句直接带跑。
 *
 * 没有 `onPick` 的渲染面（报告正文、AS-BOT 只读面等）**只给可读清单、不给按钮**：
 * 一个点了没反应的按钮比没有入口更糟。
 */
import { useTranslation } from 'react-i18next';
import { Lightbulb } from 'lucide-react';

export interface CasesItem {
  /** 短标题（缺省时回落到问句本身） */
  label: string;
  /** 点击后填进输入框的完整问句 */
  question: string;
}

interface Props {
  items: CasesItem[];
  /** 点击入口的回传（预填输入框）。不传 = 该渲染面没有输入框可填。 */
  onPick?: (question: string) => void;
}

export default function CasesEntry({ items, onPick }: Props) {
  const { t } = useTranslation('chat');
  if (!items.length) return null;

  return (
    <div className="my-3 rounded-lg border bg-card px-3 py-2.5">
      <div className="mb-1.5 flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
        <Lightbulb className="h-3.5 w-3.5" />
        <span className="font-medium text-foreground">{t('cases.title')}</span>
        {onPick && <span>{t('cases.hint')}</span>}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {items.map((it, i) =>
          onPick ? (
            <button
              key={`${i}-${it.question}`}
              type="button"
              title={it.question}
              onClick={() => onPick(it.question)}
              className="max-w-full truncate rounded-full border border-border bg-muted/40 px-2.5 py-1 text-left text-xs text-foreground transition-colors hover:border-primary/50 hover:bg-muted"
            >
              {it.label}
            </button>
          ) : (
            <span
              key={`${i}-${it.question}`}
              title={it.question}
              className="max-w-full truncate rounded-full border border-border bg-muted/40 px-2.5 py-1 text-xs text-foreground"
            >
              {it.label}
            </span>
          ),
        )}
      </div>
    </div>
  );
}
