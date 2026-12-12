// Studio 输入框的「@」目标资源面板 —— **先选类型，再输入名称搜索，不展开全量**。
//
// 为什么是两段式：看板/数据集/知识库/本体对象动辄上百条，全量铺开既选不动（要滚动找），
// 也会把整份资源名一次灌进前端。所以 `@` 先出**类型菜单**（能力对应的资源种类），
// 选定类型后必须**输入名称关键字**才检索 —— 服务端契约层同样强制 `q` 非空
// （`studio_targets.search` 空关键字直接 400），前端不给「不带关键字就列全部」的旁路。
//
// 为什么选中后不往输入框留 `@xxx`：与文件引用同理，名字不是引用凭据（同名/改名都会错），
// 凭据在 chip 上挂着随请求体提交；正文里留一串 @文字 反而会被模型当成问题的一部分。
//
// 与 `/`、`@` 文件面板同一套键位（↑↓ 选、Enter/Tab 选、Esc 退出），用户不必记两套交互。
import { useEffect, useRef, type ReactNode } from 'react';
import { Boxes, LayoutDashboard, Database, BookOpen, Search } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import i18n from '@/i18n';

/** 类型菜单项（服务端下发；不可用的类型如实带 reason，不静默少返）。 */
export interface StudioTargetKind { kind: string; label: string; available: boolean; reason: string }
/** 搜索命中项。`executable=false` = 该数据集当前无可用数据源（如实透出，不假装可用）。 */
export interface StudioTargetItem { id: string | number; name: string; extra?: string; executable?: boolean }
/** 发送时上送的目标（id/name 会在服务端按可见性复验并取权威 name）。 */
export interface StudioTarget { kind: string; id: string | number; name: string }

/** 一轮最多指定多少个目标（与服务端 studio_targets.MAX_TARGETS 同值，超出由服务端拒）。 */
export const MAX_STUDIO_TARGETS = 8;

/**
 * `@` 的等价触发符（均为单字符）：中文输入法中文标点模式下 Shift+2 出的是全角「＠」。
 * 与文件面板同理——不认它就是逼用户先切输入法。
 */
export const STUDIO_TRIGGERS = ['@', '＠'];
/** 写给用户看的触发符写法（与 STUDIO_TRIGGERS 同源）；调用期取当前语言，勿缓存到模块级常量 */
export const studioTriggerHint = (): string => i18n.t('chat:studioTargets.triggerHint');

const KIND_ICONS: Record<string, typeof Boxes> = {
  ontology_model: Boxes,
  ontology_object: Boxes,
  dashboard: LayoutDashboard,
  dataset: Database,
  knowledge_base: BookOpen,
};

/**
 * 类型别名：`@` 后先报一个类型名就锁定该类型（`@看板 销售`）。
 * 中文别名是输入法解析契约（不是界面文案），用 Unicode 转义保留，不随语言切换变化。
 * 与服务端 `studio_targets.KINDS` 的 kind 一一对应；服务端才是真值源，这里只做输入解析。
 *
 * 本体与本体对象是**两种粒度**：`@本体` 锁本体，`@本体对象` 锁对象（对象只是本体的属性之一）。
 */
const KIND_ALIASES: Record<string, string> = {
  ontology_model: 'ontology_model', ontology: 'ontology_model',
  '\u672c\u4f53': 'ontology_model',
  ontology_object: 'ontology_object', object: 'ontology_object',
  '\u672c\u4f53\u5bf9\u8c61': 'ontology_object',
  dashboard: 'dashboard', dashboards: 'dashboard',
  '\u770b\u677f': 'dashboard',
  dataset: 'dataset', datasets: 'dataset',
  '\u6570\u636e\u96c6': 'dataset',
  knowledge_base: 'knowledge_base', kb: 'knowledge_base', knowledge: 'knowledge_base',
  '\u77e5\u8bc6\u5e93': 'knowledge_base', '\u77e5\u8bc6': 'knowledge_base',
};

/** 把类型 key 写回输入框时用的别名（中文优先：用户看到的就是他刚打的那个词）。 */
const KIND_WRITE_ALIAS: Record<string, string> = {
  ontology_model: '\u672c\u4f53',
  ontology_object: '\u672c\u4f53\u5bf9\u8c61',
  dashboard: '\u770b\u677f',
  dataset: '\u6570\u636e\u96c6',
  knowledge_base: '\u77e5\u8bc6\u5e93',
  // 内容条目：服务端 KINDS 里已有（`@` 可挂），展示名与输入别名保持同一份
  content_article: '\u5185\u5bb9\u6761\u76ee',
};

export function kindAliasOf(kind: string): string {
  return KIND_WRITE_ALIAS[kind] || kind;
}

/**
 * 类型展示名（给已发出的消息 chip 用）。
 *
 * 服务端 `studio_targets.KINDS` 才是真值源；这里只在消息渲染拿不到服务端下发的标签时
 * 兜底用同一份中文名，**不得**在这里另立一套类型清单（否则与服务端漂移）。
 */
export function kindLabelOf(kind: string): string {
  return KIND_WRITE_ALIAS[kind] || kind;
}

function lastTriggerAt(before: string): number {
  return STUDIO_TRIGGERS.reduce((acc, ch) => Math.max(acc, before.lastIndexOf(ch)), -1);
}

export interface StudioQuery { token: string; kind: string | null; keyword: string }

/**
 * 取光标前正在输入的「触发符 + 类型 + 关键字」片段。
 *
 * 与文件面板的差别：这里**允许一个空白**，用来分隔「类型」与「关键字」（`@看板 销售`）；
 * 其余带空白的仍不是检索（避免把正文里的 @ 提及当成面板）。
 * `kind` 为 null = 还没选定类型（阶段 1），此时 `keyword` 是正在输入的类型名，用于过滤类型菜单。
 */
export function studioQueryOf(value: string, caret: number): StudioQuery | null {
  const before = value.slice(0, Math.max(0, caret));
  const at = lastTriggerAt(before);
  if (at < 0) return null;
  const token = before.slice(at + 1);
  const trimmed = token.trim();
  if (!trimmed) return { token: '', kind: null, keyword: '' };
  const sp = trimmed.search(/\s/);
  if (sp < 0) {
    const head = trimmed.toLowerCase();
    // 只打了类型名（且已完整命中）→ 直接进阶段 2，关键字为空
    return { token: trimmed, kind: KIND_ALIASES[head] ?? null, keyword: KIND_ALIASES[head] ? '' : trimmed };
  }
  const head = trimmed.slice(0, sp).trim().toLowerCase();
  const kind = KIND_ALIASES[head];
  if (!kind) return null;      // 带空白但首段不是类型名 → 是普通文字，不弹面板
  return { token: trimmed, kind, keyword: trimmed.slice(sp + 1).trim() };
}

/** 摘掉光标前正在输入的「触发符 + 片段」（Esc 退出、选中后清理共用）。 */
export function stripStudioToken(value: string, caret: number): string {
  const at = lastTriggerAt(value.slice(0, Math.max(0, caret)));
  return at < 0 ? value : value.slice(0, at) + value.slice(Math.max(0, caret));
}

/**
 * 选定类型后把输入片段改写成 `@<类型> `（保留光标在末尾），用户接着打关键字。
 * 返回 `[新值, 新光标]`。
 */
export function applyStudioKind(value: string, caret: number, kind: string): [string, number] {
  const at = lastTriggerAt(value.slice(0, Math.max(0, caret)));
  if (at < 0) return [value, caret];
  const head = value.slice(0, at);
  const tail = value.slice(Math.max(0, caret));
  const inserted = `${STUDIO_TRIGGERS[0]}${kindAliasOf(kind)} `;
  return [head + inserted + tail, head.length + inserted.length];
}

/** 候选清单滚动区：限高落在原生 div 上（理由同 SlashCommandMenu / CloudFileMenu）。 */
function ScrollList({ activeIndex, children }: { activeIndex: number; children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current?.querySelector('[data-active]');
    // 可选调用：jsdom 不实现 scrollIntoView，不能让它把用例抱崩
    el?.scrollIntoView?.({ block: 'nearest' });
  }, [activeIndex]);
  return <div ref={ref} className="max-h-[260px] min-h-[96px] overflow-y-auto">{children}</div>;
}

function Key({ children }: { children: ReactNode }) {
  return (
    <span className="rounded border border-border/70 bg-muted/60 px-1.5 py-0.5 font-mono text-[11px] leading-none text-muted-foreground">
      {children}
    </span>
  );
}

export default function StudioTargetMenu({
  kind, kinds, items, total, truncated, keyword, activeIndex, onHover, onPickKind, onPickItem,
  loading, error, notes,
}: {
  /** 空串 = 阶段 1（类型菜单）；非空 = 阶段 2（该类型的名称搜索） */
  kind: string;
  kinds: StudioTargetKind[];
  items: StudioTargetItem[];
  total: number;
  truncated: boolean;
  keyword: string;
  activeIndex: number;
  onHover: (index: number) => void;
  onPickKind: (k: StudioTargetKind) => void;
  onPickItem: (item: StudioTargetItem) => void;
  loading?: boolean;
  error?: string;
  /** 服务端带回的可诊断说明（如“系统能力面判定失败，本轮不含系统本体对象”） */
  notes?: string[];
}) {
  const { t } = useTranslation('chat');
  const shell = 'absolute bottom-full left-0 right-0 z-30 mb-2 rounded-xl border bg-card shadow-lg';
  if (error) {
    // 候选加载失败必须可见，不得静默当成“你没有可选的资源”
    return <div className={`${shell} px-4 py-3 text-[13px] text-destructive`}>{error}</div>;
  }

  const footer = (
    <div className="flex items-center gap-5 border-t bg-card px-4 py-2 text-[11px] text-muted-foreground/90">
      <span className="flex items-center gap-1.5"><Key>↑↓</Key> {t('studioTargets.keySelect')}</span>
      <span className="flex items-center gap-1.5"><Key>Enter</Key> / <Key>Tab</Key> {t('studioTargets.keyPick')}</span>
      <span className="ml-auto flex items-center gap-1.5"><Key>Esc</Key> {t('studioTargets.keyExit')}</span>
    </div>
  );

  // ── 阶段 1：类型菜单 ──────────────────────────────────────────────
  if (!kind) {
    if (loading && !kinds.length) {
      return <div className={`${shell} px-4 py-3 text-[13px] text-muted-foreground`}>{t('studioTargets.loading')}</div>;
    }
    if (!kinds.length) {
      return <div className={`${shell} px-4 py-3 text-[13px] text-muted-foreground`}>{t('studioTargets.noKinds')}</div>;
    }
    return (
      <div className={shell}>
        <div className="border-b px-4 pt-2.5 pb-2 text-[12px] text-muted-foreground">
          {t('studioTargets.typeTitle')}
        </div>
        <ScrollList activeIndex={activeIndex}>
          <div className="py-1">
            {kinds.map((k, i) => {
              const Icon = KIND_ICONS[k.kind] || Boxes;
              return (
                <button
                  key={k.kind}
                  type="button"
                  data-active={i === activeIndex || undefined}
                  disabled={!k.available}
                  title={k.available ? undefined : k.reason}
                  onMouseEnter={() => onHover(i)}
                  onClick={() => k.available && onPickKind(k)}
                  className={`flex w-full items-center gap-2.5 px-4 py-2 text-left text-sm ${
                    !k.available ? 'cursor-not-allowed text-muted-foreground/45'
                      : i === activeIndex ? 'bg-primary/10 text-primary' : 'hover:bg-muted/60'
                  }`}
                >
                  <Icon className="h-4 w-4 shrink-0 opacity-70" />
                  <span className="shrink-0 font-semibold">{k.label}</span>
                  {!k.available && (
                    <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground/70">{k.reason}</span>
                  )}
                </button>
              );
            })}
          </div>
        </ScrollList>
        {footer}
      </div>
    );
  }

  // ── 阶段 2：按名称关键字搜索（关键字为空时不检索、不列全量）──────────
  const kindLabel = kinds.find(k => k.kind === kind)?.label || kind;
  if (!keyword) {
    return (
      <div className={`${shell} px-4 py-3 text-[13px] text-muted-foreground`}>
        <div className="flex items-center gap-2">
          <Search className="h-3.5 w-3.5 shrink-0 opacity-70" />
          {t('studioTargets.searchHint', { label: kindLabel })}
        </div>
        <div className="mt-1 text-[12px] opacity-80">{t('studioTargets.searchHintSub')}</div>
      </div>
    );
  }
  if (loading && !items.length) {
    return <div className={`${shell} px-4 py-3 text-[13px] text-muted-foreground`}>{t('studioTargets.loading')}</div>;
  }
  if (!items.length) {
    return (
      <div className={`${shell} px-4 py-3 text-[13px] text-muted-foreground`}>
        {t('studioTargets.emptyKw', { label: kindLabel, kw: keyword })}
      </div>
    );
  }
  return (
    <div className={shell}>
      <div className="border-b px-4 pt-2.5 pb-2 text-[12px] text-muted-foreground">
        {t('studioTargets.resultTitle', { label: kindLabel, kw: keyword })}
        {truncated && <span className="ml-1 opacity-80">{t('studioTargets.truncated', { total })}</span>}
        {(notes || []).map((n, i) => (
          <span key={i} className="ml-1 opacity-80">· {n}</span>
        ))}
      </div>
      <ScrollList activeIndex={activeIndex}>
        <div className="py-1">
          {items.map((item, i) => (
            <button
              key={`${kind}:${item.id}`}
              type="button"
              data-active={i === activeIndex || undefined}
              onMouseEnter={() => onHover(i)}
              onClick={() => onPickItem(item)}
              className={`flex w-full items-center gap-2.5 px-4 py-2 text-left text-sm ${
                i === activeIndex ? 'bg-primary/10 text-primary' : 'hover:bg-muted/60'
              }`}
            >
              <span className="max-w-[46%] shrink-0 truncate font-semibold" title={item.name}>{item.name}</span>
              {item.extra && (
                <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground">{item.extra}</span>
              )}
              {item.executable === false && (
                <span className="shrink-0 text-[11px] text-muted-foreground/80">
                  {t('studioTargets.noExec')}
                </span>
              )}
            </button>
          ))}
        </div>
      </ScrollList>
      {footer}
    </div>
  );
}
