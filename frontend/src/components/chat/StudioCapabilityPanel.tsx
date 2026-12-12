// Studio 系统能力清单面板 —— 最左侧菜单点了某个系统能力后，列出它的条目。
//
// 与 `@` 目标面板的差别是**有意**的：`@` 是「指向具体某个」的输入动作，契约层强制先输关键字
// （`studio_targets.search` 空关键字直接 400）；清单是用户**显式打开**的浏览面，允许无关键字
// 翻页，但必须是服务端真分页（`GET /chat/studio-panel` 的 `{items,total,page,page_size,has_more}`），
// 不把全量拉回前端当缓存用。
//
// 每个条目两个动作：
// * 「对话」—— 把这一条挂成本轮目标（看板/数据集/内容条目/本体 → `@` 目标 chip；技能 → 技能 chip），
//   模型才知道本轮要动的是**哪一个**；
// * 「详情」/「编辑」—— 「详情」跳到它自己的页面，**只在真有逐条深链时给**（看板 / 数据集）；
//   「知识库」这一项列的是**内容管理条目**（用户 2026-12-12 口径：知识库以内容管理为主体），
//   它的逐条动作是「编辑」：就地打开内容编辑器改正文，不跳页、不另造第二套编辑器。
//   本体与技能在产品里没有逐条详情页（建模页只认 `?tab=`，技能页无参数），给一个跳过去
//   找不到的链接比不给更糟，所以那两类只给「对话」并在头部写明原因。
//
// 「语义资产」这一项（用户 2026-12-12 口径）= 本体 + 指标 + 维度三类语义口径资产，面板内按
// 子类型切换（可用性与原因由服务端 `sub_kinds` 下发，不可用的一类如实写权限码、不可点）：
// 本体条目下挂可见对象（对象是本体的属性，不另开条目）；指标/维度只列**已启用**的口径行，
// 且**不可挂成本轮目标**（`@` 不认这两类，服务端回 `pickable=false`）—— 这时不给「对话」
// 按钮并在头部写明原因，不给一个挂了也发不出去的目标。
//
// 失败显式暴露（no-silent-degradation）：加载失败给错误 + 重试，不静默成「没有条目」。
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle, Boxes, ChevronLeft, ChevronRight, Database,
  ExternalLink, FileText, Gauge, LayoutDashboard, Loader2, MessageSquarePlus, Pencil, Ruler, Search, Wrench, X,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import client from '@/api/client';
import { useHasPerm } from '@/stores/permissionStore';

/** 清单条目（服务端下发；字段含义与 `studio_targets` 的命中项一致）。 */
export interface StudioPanelItem {
  id: string | number;
  name: string;
  extra?: string;
  /** 数据集专用：当前无可用数据源（如实透出，不假装可用） */
  executable?: boolean;
  /** 内容条目专用：就地打开内容编辑器要用的业务标识（不是内部主键） */
  slug?: string;
  /** 内容条目专用：同步进内容知识库的状态（失败原因必须显示，不静默丢） */
  kb_sync?: {
    kb_name?: string; doc_title?: string; state?: string;
    synced_at?: string; stale?: boolean; last_error?: string;
  } | null;
  /** 本体专用：它下面的对象（业务名 + key）。对象是本体的属性，不在清单里另开条目 */
  objects?: { id: string; name: string }[];
}

/** 多子类型能力（语义资产）的一个子类型：可用性 + 不可用原因（服务端原样下发）。 */
export interface StudioPanelSubKind {
  kind: string;
  label: string;
  available: boolean;
  reason: string;
}

export interface StudioPanelPayload {
  capability: string;
  label: string;
  kind: string;
  /** 条目类型在 `@` 里的展示名（服务端 `studio_targets.KINDS` 单一真值源），挂 chip 用 */
  kind_label?: string;
  /** 能不能挂成本轮目标：指标/维度不在 `@` 的类型里 → false（不给一个挂了也发不出去的目标） */
  pickable?: boolean;
  /** 子类型清单（仅多子类型能力有；单类型能力为空数组或缺省） */
  sub_kinds?: StudioPanelSubKind[];
  keyword: string;
  items: StudioPanelItem[];
  total: number;
  page: number;
  page_size: number;
  has_more: boolean;
  notes: string[];
}

/** 每页条数：与服务端 `studio_panels.DEFAULT_PAGE_SIZE` 同值（服务端还会夹死 1~50）。 */
export const STUDIO_PANEL_PAGE_SIZE = 20;

const KIND_ICONS: Record<string, typeof Boxes> = {
  ontology_model: Boxes,
  ontology_object: Boxes,
  metric: Gauge,
  dimension: Ruler,
  dashboard: LayoutDashboard,
  dataset: Database,
  content_article: FileText,
  skill: Wrench,
};

/**
 * 逐条详情页路径；**没有真实深链的类型返回 null**（不给死链）。
 *
 * 内容条目（`content_article`）有意返回 null：它的逐条动作是就地「编辑」，
 * 另造一条详情深链等于把同一篇内容拆成两个入口。
 */
export function studioDetailPath(kind: string, item: StudioPanelItem, workspaceId: number): string | null {
  if (kind === 'dashboard') return workspaceId ? `/ws/${workspaceId}/dashboards/${item.id}` : null;
  if (kind === 'dataset') return `/data/datasets/${item.id}`;
  return null;
}

/** 这类能力有没有逐条详情页（决定头部要不要写「暂无详情页」的说明）。 */
export function studioKindHasDetail(kind: string): boolean {
  return kind === 'dashboard' || kind === 'dataset';
}

/** 这类能力的逐条动作是**就地编辑**（内容条目）；与「详情」互斥，不两头都给入口。 */
export function studioKindHasEdit(kind: string): boolean {
  return kind === 'content_article';
}

export default function StudioCapabilityPanel({
  capability, workspaceId, asBotKey, pickedKeys, onPick, onOpenDetail, onEdit, onClose, refreshToken = 0,
}: {
  /** 系统能力菜单码（`data:ontology` / `system:dashboards` …）；空 = 不渲染 */
  capability: string;
  workspaceId: number;
  asBotKey: string;
  /** 已挂到本轮对话里的条目键（`${kind}:${id}`），用于把「对话」按钮置为已选 */
  pickedKeys: string[];
  /** `label` = 该条目类型的展示名（服务端权威），挂 chip 时要用，不能退化成裸 kind key */
  onPick: (kind: string, item: StudioPanelItem, label: string) => void;
  onOpenDetail: (kind: string, item: StudioPanelItem) => void;
  /** 就地编辑内容条目：面板不自己开编辑器（编辑器宿主是 Chat，保存后要刷新的是本面板） */
  onEdit: (kind: string, item: StudioPanelItem) => void;
  onClose: () => void;
  /** 外部触发重拉当前页（内容保存成功后刷新，改动要立刻反映在清单上） */
  refreshToken?: number;
}) {
  const { t } = useTranslation('chat');
  const [keyword, setKeyword] = useState('');
  const [debounced, setDebounced] = useState('');
  const [page, setPage] = useState(1);
  const [payload, setPayload] = useState<StudioPanelPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [reloadKey, setReloadKey] = useState(0);
  /** 多子类型能力当前请求的子类型；空 = 让服务端落到该角色第一个可用的子类型 */
  const [subKind, setSubKind] = useState('');
  /** 编辑入口按权限码裁决（`article:manage`）：无码不给一个点了必 403 的按钮 */
  const canEditArticle = useHasPerm('article:manage');
  /** 本体卡片的对象列表展开态（按 `${kind}:${id}` 记；换能力时清空，不把 A 的展开态带进 B） */
  const [expandedKeys, setExpandedKeys] = useState<Record<string, boolean>>({});

  // 换能力 = 换清单：关键字、页码、子类型、上一份结果全部清掉（不把 A 的清单留在 B 的面板里）
  useEffect(() => {
    setKeyword(''); setDebounced(''); setPage(1); setPayload(null); setExpandedKeys({});
    setSubKind('');
  }, [capability]);

  // 关键字防抖：与 `@` 面板同一节奏（250ms），不每敲一个字打一次接口
  useEffect(() => {
    const timer = window.setTimeout(() => { setDebounced(keyword.trim()); setPage(1); }, 250);
    return () => window.clearTimeout(timer);
  }, [keyword]);

  useEffect(() => {
    if (!capability) return;
    let cancelled = false;
    setLoading(true);
    setError('');
    client.get('/chat/studio-panel', {
      params: {
        workspace_id: workspaceId || 0,
        capability,
        q: debounced,
        as_bot_key: asBotKey || '',
        kind: subKind,
        page,
        page_size: STUDIO_PANEL_PAGE_SIZE,
      },
    })
      .then(({ data }) => { if (!cancelled) setPayload(data as StudioPanelPayload); })
      .catch((e: any) => {
        if (cancelled) return;
        setPayload(null);
        // 加载失败必须可见（不能静默成「这个能力下没有条目」）
        setError(e?.response?.data?.detail || t('studioPanels.loadFailed'));
      })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [capability, workspaceId, asBotKey, debounced, page, reloadKey, refreshToken, subKind, t]);

  if (!capability) return null;

  const kind = payload?.kind || '';
  // 切子类型时上一份响应还在：先别把上一类的条目/条数当成这一类画出来（等服务端回来）
  const staleKind = !!subKind && !!payload && payload.kind !== subKind;
  const items = staleKind ? [] : (payload?.items || []);
  const total = staleKind ? 0 : Number(payload?.total || 0);
  const pageSize = Number(payload?.page_size || STUDIO_PANEL_PAGE_SIZE);
  const pages = Math.max(1, Math.ceil(total / Math.max(1, pageSize)));
  const Icon = KIND_ICONS[kind] || Boxes;
  // 服务端没回 pickable（单类型能力）按可挂处理；明确回 false 就不给「对话」按钮
  const pickable = payload?.pickable !== false;
  const subKinds = payload?.sub_kinds || [];
  // 页签高亮跟服务端**实际落到**的子类型走（未指定时服务端落到第一个可用子类型）
  const activeKind = kind || subKind;
  // 清单没回来前不编造能力名（ui-resource-display）：用中性标题占位，正文里给加载/失败态
  const title = payload?.label || t('studioPanels.panelTitle');
  // chip 用**条目类型**的展示名（与提示词里的目标段同源），不是能力展示名
  const kindLabel = payload?.kind_label || title;

  return (
    <aside
      aria-label={t('studioPanels.panelAria')}
      className="flex w-[300px] flex-shrink-0 flex-col border-r bg-muted/20"
    >
      <div className="flex items-center gap-2 border-b px-3 py-2.5">
        <Icon className="h-4 w-4 shrink-0 text-primary" />
        <h2 className="min-w-0 flex-1 truncate text-sm font-semibold" title={title}>{title}</h2>
        <Button
          variant="ghost" size="sm" className="h-7 w-7 shrink-0 p-0 text-muted-foreground"
          onClick={onClose} title={t('studioPanels.close')} aria-label={t('studioPanels.close')}
        >
          <X className="h-3.5 w-3.5" />
        </Button>
      </div>

      {/* 子类型切换（语义资产：本体 / 指标 / 维度）；不可用的如实禁用 + 写权限码原因 */}
      {subKinds.length > 1 && (
        <div
          role="tablist" aria-label={t('studioPanels.subKindAria')}
          className="flex flex-wrap gap-1 border-b px-3 py-2"
        >
          {subKinds.map(sub => (
            <button
              key={sub.kind}
              type="button"
              role="tab"
              aria-selected={activeKind === sub.kind}
              disabled={!sub.available}
              title={sub.available ? undefined : sub.reason}
              onClick={() => { setSubKind(sub.kind); setPage(1); }}
              className={`rounded-md px-2 py-1 text-[11px] transition-colors ${
                activeKind === sub.kind
                  ? 'bg-primary text-primary-foreground'
                  : sub.available
                    ? 'bg-muted text-muted-foreground hover:text-foreground'
                    : 'cursor-not-allowed bg-muted/50 text-muted-foreground/50'
              }`}
            >
              {sub.label}
            </button>
          ))}
        </div>
      )}

      <div className="border-b px-3 py-2">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={keyword}
            onChange={e => setKeyword(e.target.value)}
            placeholder={t('studioPanels.searchPlaceholder', { label: payload?.label || t('studioPanels.panelTitle') })}
            className="h-8 pl-7 text-xs"
            aria-label={t('studioPanels.searchPlaceholder', { label: payload?.label || t('studioPanels.panelTitle') })}
          />
        </div>
        {kind && !studioKindHasDetail(kind) && !studioKindHasEdit(kind) && (
          <p className="mt-1.5 text-[11px] leading-4 text-muted-foreground">
            {pickable ? t('studioPanels.noDetail') : t('studioPanels.notPickable')}
          </p>
        )}
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto p-2">
        {error && (
          <div role="alert" className="space-y-2 rounded-md border border-destructive/40 bg-destructive/5 p-2 text-xs text-destructive">
            <p className="flex items-start gap-1.5">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span className="min-w-0 break-words">{error}</span>
            </p>
            <Button variant="outline" size="sm" className="h-7 text-xs" onClick={() => setReloadKey(k => k + 1)}>
              {t('studioPanels.retry')}
            </Button>
          </div>
        )}

        {!error && loading && !items.length && (
          <p className="flex items-center gap-1.5 p-2 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            {t('studioPanels.loading')}
          </p>
        )}

        {!error && !loading && !items.length && (
          <p className="p-2 text-xs text-muted-foreground">
            {debounced
              ? t('studioPanels.emptyKw', { label: payload?.label || t('studioPanels.panelTitle'), kw: debounced })
              : t('studioPanels.empty', { label: payload?.label || t('studioPanels.panelTitle') })}
          </p>
        )}

        {!error && items.length > 0 && (
          <ul className="space-y-1">
            {items.map(item => {
              const key = `${kind}:${item.id}`;
              const picked = pickedKeys.includes(key);
              const expanded = !!expandedKeys[key];
              const detailPath = studioDetailPath(kind, item, workspaceId);
              const editable = studioKindHasEdit(kind) && !!item.slug && canEditArticle;
              return (
                // id 只放 title 供排查，界面上永远显示业务名（ui-resource-display）
                <li key={key} title={String(item.id)} className="rounded-md border border-border/60 bg-card px-2 py-1.5">
                  <div className="flex items-start gap-1.5">
                    <span className="min-w-0 flex-1 truncate text-xs font-medium" title={item.name}>{item.name}</span>
                    {item.executable === false && (
                      <span className="shrink-0 text-[10px] text-muted-foreground/80">{t('studioTargets.noExec')}</span>
                    )}
                  </div>
                  {item.extra && (
                    <p className="mt-0.5 truncate text-[10px] text-muted-foreground" title={item.extra}>{item.extra}</p>
                  )}
                  {item.kb_sync?.last_error && (
                    <p className="mt-0.5 text-[10px] leading-4 text-destructive/80" title={item.kb_sync.last_error}>
                      {t('studioPanels.syncFailed', { reason: item.kb_sync.last_error })}
                    </p>
                  )}
                  {/* 本体：对象是它的属性 —— 给计数，点开看全量对象业务名（key 只放 title 供排查） */}
                  {item.objects && (
                    <div className="mt-1">
                      <button
                        type="button"
                        aria-expanded={expanded}
                        title={expanded ? t('studioPanels.objectsCollapse') : t('studioPanels.objectsExpand')}
                        onClick={() => setExpandedKeys(prev => ({ ...prev, [key]: !prev[key] }))}
                        className="flex w-full items-center gap-1 text-left text-[10px] text-muted-foreground hover:text-foreground"
                      >
                        <ChevronRight className={`h-3 w-3 shrink-0 transition-transform ${expanded ? 'rotate-90' : ''}`} />
                        {t('studioPanels.objectsCount', { count: item.objects.length })}
                      </button>
                      {expanded && (
                        <ul className="mt-1 space-y-0.5 pl-4">
                          {item.objects.map(obj => (
                            <li key={obj.id} title={obj.id} className="truncate text-[11px] text-muted-foreground">
                              {obj.name}
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                  <div className="mt-1.5 flex items-center gap-1.5">
                    {/* 不可挂的类型（指标/维度）不给按钮：挂了也发不出去 */}
                    {pickable && (
                      <Button
                        variant={picked ? 'secondary' : 'outline'}
                        size="sm"
                        className="h-6 px-2 text-[11px]"
                        disabled={picked}
                        onClick={() => onPick(kind, item, kindLabel)}
                      >
                        <MessageSquarePlus className="mr-1 h-3 w-3" />
                        {picked ? t('studioPanels.picked') : t('studioPanels.pick')}
                      </Button>
                    )}
                    {detailPath && (
                      <Button
                        variant="ghost" size="sm" className="h-6 px-2 text-[11px]"
                        onClick={() => onOpenDetail(kind, item)}
                        title={detailPath}
                      >
                        <ExternalLink className="mr-1 h-3 w-3" />
                        {t('studioPanels.detail')}
                      </Button>
                    )}
                    {editable && (
                      <Button
                        variant="ghost" size="sm" className="h-6 px-2 text-[11px]"
                        onClick={() => onEdit(kind, item)}
                      >
                        <Pencil className="mr-1 h-3 w-3" />
                        {t('studioPanels.edit')}
                      </Button>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
        )}

        {!error && (payload?.notes || []).map((n, i) => (
          <p key={i} className="mt-2 px-1 text-[11px] leading-4 text-muted-foreground">· {n}</p>
        ))}
      </div>

      {/* 分页由服务端裁决（total/has_more 都来自 COUNT，不是当前页长度） */}
      <div className="flex items-center gap-1.5 border-t px-3 py-2 text-[11px] text-muted-foreground">
        <span>{t('studioPanels.total', { total })}</span>
        <span className="ml-auto">{t('studioPanels.page', { page, pages })}</span>
        <Button
          variant="ghost" size="sm" className="h-6 w-6 p-0"
          disabled={page <= 1 || loading}
          aria-label={t('studioPanels.prev')} title={t('studioPanels.prev')}
          onClick={() => setPage(p => Math.max(1, p - 1))}
        >
          <ChevronLeft className="h-3.5 w-3.5" />
        </Button>
        <Button
          variant="ghost" size="sm" className="h-6 w-6 p-0"
          disabled={!payload?.has_more || loading}
          aria-label={t('studioPanels.next')} title={t('studioPanels.next')}
          onClick={() => setPage(p => p + 1)}
        >
          <ChevronRight className="h-3.5 w-3.5" />
        </Button>
      </div>
    </aside>
  );
}
