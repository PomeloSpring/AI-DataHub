/**
 * 模型工作区附加页签：图谱可视化(嵌入) 与 对象×标签。
 *
 * ModelGraphTab: 可视化整体并入工作区 —— 按当前模型的数据源拉图,
 *   支持 总览/表关系/业务知识/血缘 四视图切换; 复用 KnowledgeGraphView(ReactFlow)。
 * ObjectTagsTab: 本模型对象(按 primary_table)已打的标签聚合视图;
 *   标签定义管理仍在标签中心, 此处解决"建模时看不到对象业务色彩"的问题。
 */
import { useState, useEffect, useCallback, useMemo } from 'react';
import { toast } from '@/lib/toast';
import client from '@/api/client';
import { ontologyApi, type ObjectColumnOption, type PropertyDriftEntry } from '@/api/ontology';
import { useGraphStore } from '@/stores/graphStore';
import KnowledgeGraphView, { NODE_CONFIG } from '@/components/graph/KnowledgeGraph';
import { detailRows, nodeTitle } from '@/components/graph/nodeDetail';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { ScrollArea } from '@/components/ui/scroll-area';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Switch } from '@/components/ui/switch';
import { Network, Tag as TagIcon, Maximize2, Minimize2, X, Plus, Pencil, Trash2, AlertTriangle, ArrowUp, ArrowDown, Loader2, Search } from 'lucide-react';
import { findObjectIndex, normalizeDocObjects, resolveObjectKey, writeObjectField, type DocObjectIssue } from '@/lib/ontologyObjects';
import { useTranslation } from 'react-i18next';
import { t } from '@/i18n/runtime';
import { hasPerm } from '@/stores/permissionStore';

// 视图已收敛为后端 GraphType.UNIFIED 单图(分域组装 总览+业务知识+物理层/血缘),
// 不再拆四视图切换; singleView 传入时仍锁定旧单视图(系统助手/图谱页兼容)。

/**
 * 同构站点部署子页（原「适用站点」）：模型级声明「这份契约适用哪些站点 + 每站点路由到哪个数据源」。
 *
 * 旧口径要为每个对象×每个站点各登记一行绑定（27 对象 × 5 站 = 135 行机械复制），
 * 现收敛为一次配置全对象共享；站点 schema 真不同时，按拍板「为该站单独配一个
 * 本体或使用源本体」表达。显示/选择一律用业务名（ui-resource-display）。
 *
 * 对象级例外（白名单机制）：「同构多站 + 个别站点才有某对象」时，在对象契约清单
 * 里点掉该对象不适用的站点即可——**未配置的对象默认全部勾选站点可用**（免逐个配置），
 * 配置过的只在所选站点可用（取数时未部署的站点直接拒查，不拿别站数据充数）。
 */
export function ModelSitesTab({ modelId, readonly }: { modelId: number; readonly?: boolean }) {
  const { t } = useTranslation('ui');
  const [sites, setSites] = useState<import('@/api/ontology').ModelSiteRow[]>([]);
  const [objects, setObjects] = useState<import('@/api/ontology').ContractObjectRow[]>([]);
  const [enabled, setEnabled] = useState<Record<string, boolean>>({});
  const [route, setRoute] = useState<Record<string, string>>({});
  /** 对象级站点白名单：key 存在 = 该对象显式限定到列出的站点；缺失 = 不限（沿用全部勾选站点） */
  const [objRules, setObjRules] = useState<Record<string, string[]>>({});
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [loaded, setLoaded] = useState(false);

  const load = useCallback(() => {
    if (!modelId) return;
    ontologyApi.sites(modelId).then((r: any) => {
      const list: import('@/api/ontology').ModelSiteRow[] = r?.data?.sites || [];
      const objs: import('@/api/ontology').ContractObjectRow[] = r?.data?.contract_objects || [];
      setSites(list);
      setObjects(objs);
      setEnabled(Object.fromEntries(list.map((s) => [s.site_code, s.selected])));
      // 站点内唯一源自动填（不要求人手输）；多源保留已配置值或留空待人选择
      setRoute(Object.fromEntries(list.map((s) => [
        s.site_code, s.datasource || (s.datasource_options.length === 1 ? s.datasource_options[0] : ''),
      ])));
      setObjRules(Object.fromEntries(objs
        .filter((o) => (o.allowed_sites || []).length)
        .map((o) => [o.object_key, [...o.allowed_sites].sort()])));
      setError('');
      setLoaded(true);
    }).catch((e: any) => {
      setError(String(e?.response?.data?.detail || e?.message || e));
      setLoaded(true);
    });
  }, [modelId]);
  useEffect(() => { load(); }, [load]);

  /** 上方已勾选的站点（对象级白名单只能在这个集合里收紧，不能扩到未部署的站） */
  const enabledCodes = useMemo(
    () => sites.filter((s) => enabled[s.site_code]).map((s) => s.site_code),
    [sites, enabled]);
  const siteLabel = useCallback(
    (code: string) => sites.find((s) => s.site_code === code)?.display_name || code,
    [sites]);
  /** 基线（后端已存配置）与当前编辑态同形状，用于 dirty 判定 */
  const baselineRules = useMemo(() => Object.fromEntries(
    objects.filter((o) => (o.allowed_sites || []).length)
      .map((o) => [o.object_key, [...o.allowed_sites].sort()]),
  ), [objects]);

  const rulesChanged = useMemo(() => {
    const keys = new Set([...Object.keys(objRules), ...Object.keys(baselineRules)]);
    for (const k of keys) {
      const a = (objRules[k] || []).join(',');
      const b = (baselineRules[k] || []).join(',');
      if (a !== b) return true;
    }
    return false;
  }, [objRules, baselineRules]);

  const dirty = loaded && (sites.some((s) => {
    const want = !!enabled[s.site_code];
    const wantDs = want ? (route[s.site_code] || '') : '';
    return want !== s.selected
      || wantDs !== (s.selected ? (s.datasource || (s.datasource_options.length === 1 ? s.datasource_options[0] : '')) : '');
  }) || rulesChanged);

  /** 点一下站点芯片：未收紧时先物化为「全部勾选站点」再增/减，保证语义是白名单而非黑名单 */
  const toggleObjectSite = (objectKey: string, code: string) => {
    if (readonly) return;
    const cur = objRules[objectKey] ?? enabledCodes;
    const next = cur.includes(code) ? cur.filter((c) => c !== code) : [...cur, code].sort();
    if (!next.length) {
      const name = objects.find((o) => o.object_key === objectKey)?.object_name || objectKey;
      setError(t('k_db27ad9c49', { p0: name }));
      return;
    }
    setError('');
    setObjRules({ ...objRules, [objectKey]: next });
  };

  const releaseObject = (objectKey: string) => {
    if (readonly) return;
    const next = { ...objRules };
    delete next[objectKey];
    setObjRules(next);
    setError('');
  };

  const save = async () => {
    const payload: { site_code: string; datasource: string }[] = [];
    for (const s of sites) {
      if (!enabled[s.site_code]) continue;
      const ds = route[s.site_code] || '';
      if (!ds) {
        setError(t('k_8857b7c9ad', { p0: s.display_name }));
        return;
      }
      payload.push({ site_code: s.site_code, datasource: ds });
    }
    // 对象级白名单跟随模型级勾选剪除（站点取消勾选后，其引用不再有意义）
    const keepCodes = new Set(payload.map((p) => p.site_code));
    const rulesOut: Record<string, string[]> = {};
    for (const [ok, codes] of Object.entries(objRules)) {
      const kept = codes.filter((c) => keepCodes.has(c));
      if (!kept.length) {
        const name = objects.find((o) => o.object_key === ok)?.object_name || ok;
        setError(t('k_a2927861cf', { p0: name }));
        return;
      }
      rulesOut[ok] = kept;
    }
    setSaving(true);
    setError('');
    try {
      const r: any = await ontologyApi.saveSites(modelId, payload, rulesOut);
      toast.success(t('k_64756ef231'));
      (r?.data?.pruned || []).forEach((msg: string) => toast.warning(msg));
      load();
    } catch (e: any) {
      // 校验失败原样外显（不静默回滚成旧配置）
      setError(String(e?.response?.data?.detail || e?.message || t('k_6de920b4e4')));
    } finally {
      setSaving(false);
    }
  };

  return (
    <ScrollArea className="h-full">
      <div className="p-3 space-y-4">
        <div className="text-xs font-medium text-muted-foreground space-y-1">
          <p>
            {t('k_cd8b33222c')}
          </p>
          <p>
            {t('k_24c42e47e8')}
          </p>
        </div>
        {error && <div className="text-xs text-destructive">{error}</div>}
        {loaded && !sites.length && (
          <div className="text-sm text-muted-foreground">
            {t('k_370daf3f0c')}
          </div>
        )}
        {!!sites.length && (
          <div className="space-y-2">
            {sites.map((s) => (
              <div key={s.site_code} className="flex items-center justify-between gap-3 border rounded px-3 py-2">
                <div className="flex items-center gap-2 min-w-0">
                  <Switch
                    checked={!!enabled[s.site_code]}
                    disabled={readonly}
                    onCheckedChange={(v) => setEnabled({ ...enabled, [s.site_code]: v })}
                  />
                  <span className="text-sm font-medium">{s.display_name}</span>
                  {!enabled[s.site_code] && (
                    <Badge variant="outline" className="text-xs text-muted-foreground">{t("k_eec46c136f")}</Badge>
                  )}
                </div>
                {enabled[s.site_code] && (
                  <Select
                    value={route[s.site_code] || undefined}
                    disabled={readonly || !s.datasource_options.length}
                    onValueChange={(v) => setRoute({ ...route, [s.site_code]: v })}
                  >
                    <SelectTrigger className="w-[220px] h-8">
                      <SelectValue placeholder={s.datasource_options.length ? t('k_5609b4cbe1') : t('k_ccfbbd77d6')} />
                    </SelectTrigger>
                    <SelectContent>
                      {s.datasource_options.map((name) => (
                        <SelectItem key={name} value={name}>{name}</SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                )}
              </div>
            ))}
            {!readonly && (
              <div className="flex items-center gap-2 pt-1">
                <Button size="sm" onClick={save} disabled={!dirty || saving}>
                  {saving ? t('k_6644f06197') : t('k_079223cf61')}
                </Button>
                {!dirty && <span className="text-xs text-muted-foreground">{t("k_38f5c9d9d7")}</span>}
              </div>
            )}
          </div>
        )}

        <div>
          <div className="text-xs font-medium text-muted-foreground mb-2">
            {t('k_7b2e57339c', { p0: objects.length, p1: Object.keys(objRules).length })}</div>
          {!objects.length && <div className="text-sm text-muted-foreground">{t("k_2aa068ab63")}</div>}
          {!!objects.length && !!enabledCodes.length && !readonly && (
            <div className="text-[11px] text-muted-foreground mb-2">
              {t('k_65178265b7')}
            </div>
          )}
          {!!objects.length && (
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-muted-foreground border-b">
                  <th className="py-1.5 pr-2 font-medium">{t("k_539cb3b0a6")}</th>
                  <th className="py-1.5 pr-2 font-medium" title={t("k_b438e67399")}>{t("k_046c1af41a")}</th>
                  <th className="py-1.5 pr-2 font-medium">{t("k_1b729397db")}</th>
                  <th className="py-1.5 pr-2 font-medium">{t("k_46262d23fe")}</th>
                  <th className="py-1.5 pr-2 font-medium">{t("k_cdc0e8f21e")}</th>
                  <th className="py-1.5 pr-2 font-medium">{t("k_0150205d5c")}</th>
                  <th className="py-1.5 font-medium whitespace-nowrap">{t("k_f5984fbcfa")}</th>
                </tr>
              </thead>
              <tbody>
                {objects.map((r, i) => (
                  <tr key={`${r.object_key}-${i}`} className="border-b last:border-0 align-top">
                    <td className="py-1.5 pr-2">{r.object_name}</td>
                    <td className="py-1.5 pr-2">{r.datasource || '—'}</td>
                    <td className="py-1.5 pr-2 font-mono">{r.physical_table || '—'}</td>
                    <td className="py-1.5 pr-2">{r.column_count}</td>
                    <td className="py-1.5 pr-2">{r.bind_kind}</td>
                    <td className="py-1.5 pr-2">
                      <Badge
                        variant="outline"
                        className={r.sync_state === 'bound' ? 'text-green-600 border-green-300' : 'text-muted-foreground'}
                      >
                        {r.sync_state === 'bound' ? t('k_3f946dd267') : (r.sync_state || '—')}
                      </Badge>
                    </td>
                    <td className="py-1.5">
                      {!enabledCodes.length ? (
                        <span className="text-muted-foreground">{t("k_b868ba9a4b")}</span>
                      ) : (
                        <div className="flex flex-wrap items-center gap-1">
                          {enabledCodes.map((code) => {
                            const on = (objRules[r.object_key] ?? enabledCodes).includes(code);
                            const label = siteLabel(code);
                            return (
                              <button
                                key={code}
                                type="button"
                                disabled={readonly}
                                title={on ? t('k_ab74fd3669', { p0: label }) : t('k_a84eaeaa03', { p0: label })}
                                onClick={() => toggleObjectSite(r.object_key, code)}
                                className={`px-1.5 py-0.5 rounded border text-[11px] whitespace-nowrap ${
                                  on
                                    ? 'border-primary/40 bg-primary/10 text-foreground'
                                    : 'border-border text-muted-foreground line-through'
                                } ${readonly ? 'cursor-default' : 'hover:border-primary/60'}`}
                              >
                                {label}
                              </button>
                            );
                          })}
                          {!!objRules[r.object_key] && !readonly && (
                            <button
                              type="button"
                              onClick={() => releaseObject(r.object_key)}
                              className="text-[11px] text-primary whitespace-nowrap"
                              title={t("k_761cfb40f1")}
                            >
                              {t('k_8441b348c3')}
                            </button>
                          )}
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </ScrollArea>
  );
}





// ── SPARQL 查线路：命中节点 → 图上高亮 ────────────────────────────────

/** 本体命名空间：与后端 `common/rdf/namespaces.ADH_NS` 同值。
 *  只用于「绝对 IRI ↔ 节点 id」互转与命名图拼装，**不声明 PREFIX**（服务端会注入）。 */
const ADH_NS = 'http://ai-datahub.org/ontology/';

/**
 * 把结果里的 IRI 映射成图节点 id —— 与后端 `GraphService._iri_to_node_id` **同口径**
 * （`iri.replace(ADH_NS, "adh:")`）。不在前端另造映射：前缀一改两边就错位，
 * 命中的节点会全部落进「不在画布上」，看起来像“查不到”。
 */
function iriToNodeId(value: string): string | null {
  if (!/^https?:\/\//i.test(value)) return null;
  return value.replace(ADH_NS, 'adh:');
}

/** 反向：节点 id → 绝对 IRI（补查 rdfs:label 时用）。 */
function nodeIdToIri(id: string): string {
  return id.startsWith('adh:') ? ADH_NS + id.slice('adh:'.length) : id;
}

/** 只放行查询类语句：UPDATE/INSERT 不在界面开口子（重建命名图走工具栏）。 */
function isReadOnlySparql(q: string): boolean {
  const body = q
    .split('\n')
    .filter((l) => !/^\s*(#|PREFIX\b|BASE\b)/i.test(l))
    .join('\n')
    .trim();
  return /^(SELECT|ASK|CONSTRUCT|DESCRIBE)\b/i.test(body);
}

/**
 * 取查询里最后一条 LIMIT（用于「撞满上限」提示）。没写 LIMIT 返回 0 = 不提示。
 * 截断必须显式说：静默少画一段线路，用户会以为“链路就长这样”。
 */
function sparqlLimitOf(q: string): number {
  const all = [...q.matchAll(/\bLIMIT\s+(\d+)/gi)];
  return all.length ? Number(all[all.length - 1][1]) : 0;
}

export function ModelGraphTab({ datasourceId, kind, domain, singleView, modelId, fill = false }: {
  datasourceId: number;
  /** 本体类型：source/business/system。图谱归属与标题按 kind，**不按 datasource_id**——
   *  业务本体跨源 datasource_id=0，旧的 `!datasource_id` 判系统域会把业务本体误标为 AS-BOT。 */
  kind?: 'source' | 'business' | 'system' | '';
  /** 业务域（business 本体的归属） */
  domain?: string;
  /** 锁定单视图(如仅总览), 不渲染切换器 */
  singleView?: string;
  /** 当前选中的本体模型 id：business 域默认按此聚焦（只看本模型对象），留空则看全业务图。 */
  modelId?: number;
  /** 内嵌在工作台画布时用 h-full 填满父容器（默认保留 68vh 视口高 + 外框，供独立页/弹窗使用） */
  fill?: boolean;
}) {
  const { t } = useTranslation('ui');
  // 系统域仅当 kind=system（不是 datasource_id=0）
  const systemScope = kind === 'system';
  // 工作区默认统一大图(unified); singleView 传入时锁定旧单视图(向后兼容)。
  const view = singleView || 'unified';
  const unified = view === 'unified';
  // 业务本体跨源: 后端按 kind 路由将业务本体建在聚合图 ds:0, 前端取数须对齐(不按 model.datasource_id)。
  const graphDatasourceId = kind === 'business' ? 0 : datasourceId;
  const isBusiness = kind === 'business';
  // 业务聚合图多模型共存：默认只加载当前选中模型（选谁看谁）；开关打开=看全业务合并图。
  const [showAllBusiness, setShowAllBusiness] = useState(false);
  // 属性默认**打开**：本体关系图的内容主体就是「对象 → 指标/维度/属性」，
  // 默认关掉的结果是用户以为本体没录属性（历史反馈两次「对象属性还是没有显示」）。
  // 关掉只是降噪选项（只留主语义对象/指标/维度）。
  const [showProps, setShowProps] = useState(true);
  const [loading, setLoading] = useState(false);
  const [fullscreen, setFullscreen] = useState(false);
  const [selected, setSelected] = useState<any | null>(null);
  /** 详情下钻栈：点邻居 chip 进去看具体内容后，还能原路返回 */
  const [navStack, setNavStack] = useState<any[]>([]);
  const { graphData, fetchGraphData } = useGraphStore();

  // ── SPARQL 查线路：命中节点 + 它们之间的边在图上高亮 ──────────────────
  const [sparqlOpen, setSparqlOpen] = useState(false);
  const [sparqlQ, setSparqlQ] = useState('');
  const [sparqlRunning, setSparqlRunning] = useState(false);
  const [sparqlErr, setSparqlErr] = useState('');
  /** 命中且在当前画布上的节点 id（传给 KnowledgeGraphView 高亮成线路） */
  const [highlightIds, setHighlightIds] = useState<Set<string>>(() => new Set());
  /** 命中但不在当前画布上的节点（未加载 / 不在本模型范围）：显式列出，不静默丢 */
  const [offGraph, setOffGraph] = useState<string[]>([]);
  /** 图外命中的业务名（补查 rdfs:label）；查不到就不编造，列表里标「未载入画布」 */
  const [offGraphLabels, setOffGraphLabels] = useState<Record<string, string>>({});
  /** 是否已执行过查询：区分「还没查」与「查了 0 命中」 */
  const [sparqlRan, setSparqlRan] = useState(false);
  /** 结果行数撞上了查询里的 LIMIT：必须显式提示，不得静默少画一段线路 */
  const [sparqlTruncated, setSparqlTruncated] = useState(0);

  /** 画布数据来自哪个命名图，SPARQL 必须打同一个图 —— 否则命中会全落「不在画布上」。
   *  口径与 load() 一致：系统域 ds:-1，业务域聚合图 ds:0，其余按数据源。 */
  const graphDs = systemScope ? -1 : graphDatasourceId;
  const graphIri = `<${ADH_NS}ds:${graphDs}>`;

  /**
   * 链路类示例：SPARQL 就是用来查链路的，所以示例一律按「一段可遍历的链路」给，
   * 而不是 `?s ?p ?o` 那种三元组转储。前缀由服务端注入，这里不声明 PREFIX。
   * LIMIT 1000：实测 ds:0 上「场景编排链」真实 960 行、「状态机链路」334 行，
   * 200 会静默截掉一大半（撞满时面板会显式提示）。
   */
  const sparqlExamples = useMemo(() => ([
    { label: t('k_6c86378e6f'), query: `SELECT ?scenario ?flow ?step ?action WHERE {\n  GRAPH ${graphIri} {\n    ?flow a adh:TaskFlow ; adh:flowOf ?scenario ; adh:hasFlowStep ?step .\n    ?step adh:stepAction ?action .\n  }\n} LIMIT 1000` },
    { label: t('k_54ab999725'), query: `SELECT ?prev ?next WHERE {\n  GRAPH ${graphIri} { ?prev adh:nextStep ?next }\n} LIMIT 1000` },
    { label: t('k_8f1c3d4a23'), query: `SELECT ?rule ?obj ?act WHERE {\n  GRAPH ${graphIri} {\n    ?rule a adh:Rule .\n    OPTIONAL { ?rule adh:triggerOn ?obj }\n    OPTIONAL { ?rule adh:controls ?act }\n  }\n} LIMIT 1000` },
    { label: t('k_3baf4467bc'), query: `SELECT ?obj ?sm ?state ?trans WHERE {\n  GRAPH ${graphIri} {\n    ?obj adh:hasStateMachine ?sm .\n    ?sm adh:hasState ?state .\n    OPTIONAL { ?sm adh:hasTransition ?trans }\n  }\n} LIMIT 1000` },
    { label: t('k_2d54aea4fe'), query: `SELECT ?from ?link ?to WHERE {\n  GRAPH ${graphIri} { ?link a adh:Link ; adh:linkFrom ?from ; adh:linkTo ?to }\n} LIMIT 1000` },
    { label: t('k_aa14b1af3e'), query: `SELECT ?scn ?obj ?act ?rule WHERE {\n  GRAPH ${graphIri} {\n    ?scn a adh:Scenario .\n    OPTIONAL { ?scn adh:usesObject ?obj }\n    OPTIONAL { ?scn adh:usesAction ?act }\n    OPTIONAL { ?scn adh:usesRule ?rule }\n  }\n} LIMIT 1000` },
  ]), [graphIri, t]);

  const clearHighlight = () => {
    setHighlightIds(new Set());
    setOffGraph([]);
    setOffGraphLabels({});
    setSparqlRan(false);
    setSparqlTruncated(0);
    setSparqlErr('');
  };

  const runSparql = async () => {
    const q = sparqlQ.trim();
    if (!q) return;
    if (!isReadOnlySparql(q)) {
      // 写语句直接拒（并清掉上一轮高亮）：留着旧结果会让人以为“这次查出来的”
      clearHighlight();
      setSparqlErr(t('k_2dc0366ff3'));
      return;
    }
    setSparqlRunning(true);
    setSparqlErr('');
    try {
      const { data } = await client.post('/graph/query', { query: q });
      const hits = new Set<string>();
      const collect = (v: unknown) => {
        const id = iriToNodeId(String(v ?? ''));
        if (id) hits.add(id);
      };
      // SELECT/ASK → records（行对象）；CONSTRUCT/DESCRIBE → triples（s/p/o）
      const rows = Array.isArray(data?.records) ? data.records : [];
      const triples = Array.isArray(data?.triples) ? data.triples : [];
      rows.forEach((row: any) => { Object.values(row ?? {}).forEach(collect); });
      triples.forEach((tr: any) => { collect(tr?.s); collect(tr?.p); collect(tr?.o); });
      // 撞满 LIMIT 必须显式说（静默截断 = 线路少画一截却看着像“就这么多”）
      const limit = sparqlLimitOf(q);
      setSparqlTruncated(limit > 0 && rows.length + triples.length >= limit ? limit : 0);
      const onCanvas = new Set((graphData?.nodes ?? []).map((n: any) => String(n.id)));
      const on = [...hits].filter((id) => onCanvas.has(id));
      const off = [...hits].filter((id) => !onCanvas.has(id)).sort();
      setHighlightIds(new Set(on));
      setOffGraph(off);
      setSparqlRan(true);
      // 图外命中补查业务名：列表给人看的必须是 name，裸 id 只能进 title（ui-resource-display）
      setOffGraphLabels({});
      if (off.length) {
        try {
          const iris = off.slice(0, 200).map((id) => `<${nodeIdToIri(id)}>`).join(' ');
          const { data: ld } = await client.post('/graph/query', {
            query: `SELECT ?n ?label WHERE {\n  GRAPH ${graphIri} {\n    VALUES ?n { ${iris} }\n    ?n rdfs:label ?label .\n  }\n}`,
          });
          const map: Record<string, string> = {};
          (Array.isArray(ld?.records) ? ld.records : []).forEach((row: any) => {
            const id = iriToNodeId(String(row?.n ?? ''));
            const label = String(row?.label ?? '');
            if (id && label && !map[id]) map[id] = label;
          });
          setOffGraphLabels(map);
        } catch {
          // 名字查不到不静默编造：列表里标「未载入画布」，id 放 title 供排查
          setOffGraphLabels({});
        }
      }
    } catch (e: any) {
      // 查询失败必须显式回错（含服务端原因）并清掉旧高亮：不留上一轮结果假装“查到了”
      clearHighlight();
      setSparqlErr(String(e?.response?.data?.detail || e?.message || t('k_9b2b07bcae')));
    } finally {
      setSparqlRunning(false);
    }
  };

  /** 线路边数：两端都命中的边（与 KnowledgeGraph 的高亮口径同源，只按图上真实存在的边连） */
  const routeEdgeCount = useMemo(() => {
    if (!highlightIds.size) return 0;
    return (graphData?.edges ?? []).filter(
      (e: any) => highlightIds.has(String(e.source)) && highlightIds.has(String(e.target))).length;
  }, [highlightIds, graphData]);
  const hitTotal = highlightIds.size + offGraph.length;

  const load = useCallback(async () => {
    setLoading(true);
    setSelected(null);
    setNavStack([]);
    // 画布内容要换：上一轮高亮是按旧节点集算的，留着会指着已经不在这张图上的东西
    setHighlightIds(new Set());
    setOffGraph([]);
    setOffGraphLabels({});
    setSparqlRan(false);
    setSparqlTruncated(0);
    try {
      // 系统域走 ds:-1(system_scope), 否则按当前模型数据源取图; 统一大图取跨源聚合图
      // 业务域默认按选中模型聚焦（model_id）；「看全业务图」或非业务域不传 model_id=全图。
      const scopedModelId = isBusiness && !showAllBusiness && modelId ? modelId : undefined;
      // 统一大图与本体总览都支持平铺属性（对象直连的语义明细）。
      const propsCapable = unified || view === 'ontology-overview';
      await fetchGraphData({
        graphType: view,
        datasourceId: graphDatasourceId,
        systemScope,
        // 模型聚焦视图按本模型全图给预算：实测联耀业务本体开属性 1468 节点 / 关属性 1034，
        // 沿用 1200/400 会把任务流/流程步骤整类静默砍掉（用户反馈「TaskFlow/FlowStep 补上」）。
        // 「看全业务合并图」同样按全图给预算（实测 2402 节点）：旧口径 1200/400 下
        // 对象+指标+维度+属性 就先吃满 1686，排在后端 _TYPE_PRIORITY 默认档（99）的
        // 行为/规则/场景/任务流/状态流转被整类砍光 —— 图例只剩 4 类可点（用户反馈
        // 「业务全景图怎么就这几个属性可以选，应该全部都可以展示」）。
        // 属性开关从此只控「画不画属性」，不再顺带砍掉别的类型预算。
        // 再长大时由下方截断提示如实告知，不静默少画。
        limit: propsCapable ? (scopedModelId ? 2000 : 2600) : 200,
        includeProperties: propsCapable ? showProps : undefined,
        modelId: scopedModelId,
      });
    } finally {
      setLoading(false);
    }
  }, [view, unified, graphDatasourceId, systemScope, showProps, showAllBusiness, isBusiness, modelId, fetchGraphData]);

  useEffect(() => { load(); }, [load]);

  const stale = graphData && (graphData.nodes.length === 0) && !loading;

  // 预算截断事实（后端带回）：丢了多少节点、丢的是哪些类型。静默少画会让用户以为
  // 「本模型没有任务流/流程步骤」，所以必须显式提示（no-silent-degradation）。
  const truncatedNodes = Number(graphData?.truncated_nodes ?? 0);
  const truncatedEdges = Number(graphData?.truncated_edges ?? 0);
  const droppedSummary = useMemo(() => {
    const byType = graphData?.dropped_by_type ?? {};
    return Object.entries(byType)
      .sort((a, b) => Number(b[1]) - Number(a[1]))
      .map(([type, n]) => `${NODE_CONFIG[type]?.label || type} ${n}`)
      .join('、');
  }, [graphData]);

  // 节点详情：把选中节点的一跳邻居按类型分组（对象 → 属性/指标/维度/关联对象）。
  // 旧实现把 node.data 原样 Object.entries 平铺，用户看到的是 iri/object_key/binding 之类内部键，
  // 「这个对象到底有哪些属性」根本看不出来（ui-resource-display：展示业务名，不展示内部标识）。
  const detailSections = useMemo(() => {
    if (!selected || !graphData) return [] as { type: string; items: { id: string; label: string; node: any }[] }[];
    const byId = new Map<string, any>(graphData.nodes.map((n: any) => [n.id, n]));
    const groups = new Map<string, { id: string; label: string; node: any }[]>();
    const seenNeighbors = new Set<string>();
    for (const e of graphData.edges) {
      const otherId = e.source === selected.id ? e.target : e.target === selected.id ? e.source : null;
      // 同一邻居只算一次：stepOfFlow/hasFlowStep 这类双向边各投一条，不去重会把
      // 「2 个步骤」画成 4 个 chip（历史缺陷）。
      if (!otherId || seenNeighbors.has(otherId)) continue;
      const n = byId.get(otherId);
      if (!n) continue;
      seenNeighbors.add(otherId);
      const type = String(n.label || n.type || '');
      const label = n.properties?.label || n.properties?.name || n.id;
      if (!groups.has(type)) groups.set(type, []);
      groups.get(type)!.push({ id: n.id, label, node: n });
    }
    // 属性排最前：这是用户点开对象最想看的东西
    const order = ['Property', 'Metric', 'Dimension', 'Action', 'Rule', 'Scenario',
      'TaskFlow', 'FlowStep', 'StateMachine', 'State', 'Transition', 'EdgeCase', 'Note',
      'Term', 'Object', 'Table', 'Column', 'DataSource', 'ETLTask'];
    const rank = (type: string) => {
      const i = order.indexOf(type);
      return i < 0 ? 99 : i;
    };
    return [...groups.entries()]
      .sort((a, b) => rank(a[0]) - rank(b[0]))
      .map(([type, items]) => ({ type, items: items.sort((x, y) => x.label.localeCompare(y.label)) }));
  }, [selected, graphData]);

  /** 选中节点的可读明细行（步骤序号/产出/消耗/规则类型/触发时机…） */
  const selectedRows = useMemo(() => detailRows(selected?.properties), [selected]);

  return (
    <div className={fullscreen
      ? 'fixed inset-0 z-50 bg-background p-4 flex flex-col'
      : fill ? 'h-full min-h-0 flex flex-col overflow-hidden'
        : 'h-[68vh] flex flex-col border rounded-lg overflow-hidden'}>
      <div className="flex items-center gap-1 px-2 py-1.5 border-b bg-muted/30 shrink-0">
        {unified ? (
          <span className="text-xs font-medium text-muted-foreground px-1">{t("k_bcbd70917c")}</span>
        ) : (
          <span className="text-xs font-medium text-muted-foreground px-1">{t("k_2bebeeaab5")}</span>
        )}
        {(unified || view === 'ontology-overview') && (
          <label className="flex items-center gap-1.5 pl-2 text-[11px] text-muted-foreground cursor-pointer select-none">
            <Switch checked={showProps} onCheckedChange={setShowProps} />
            {t('k_7566a7315d')}
          </label>
        )}
        {isBusiness && !!modelId && (
          <label className="flex items-center gap-1.5 pl-2 text-[11px] text-muted-foreground cursor-pointer select-none"
            title={t("k_d5bf58dd5f")}>
            <Switch checked={showAllBusiness} onCheckedChange={setShowAllBusiness} />
            {t('k_0f9ad366f2')}
          </label>
        )}
        <span className="ml-auto text-[11px] text-muted-foreground">
          {systemScope ? t('k_dac2018ccd')
            : kind === 'business' ? t('k_ae4250f7e4', {
              p0: domain ? t('k_45fdbccd1b', { p0: domain }) : '',
              p1: showAllBusiness ? t('k_e5570dd407') : t('k_e18ae87522'),
            })
            : kind === 'source' ? t('k_2f51081dde', { p0: datasourceId })
            : singleView ? t('k_ecf61faaf7') : t('k_345f1060a8', { p0: datasourceId })} · {loading ? t('k_300ee3dee4') : t('k_faf141c63b', { p0: graphData?.nodes.length ?? 0, p1: graphData?.edges.length ?? 0 })}
        </span>
        {hasPerm('graph:manage') && (
          <Button size="sm" variant={sparqlOpen ? 'secondary' : 'ghost'} className="h-7 text-xs"
            aria-pressed={sparqlOpen} onClick={() => setSparqlOpen((v) => !v)}>
            <Search className="mr-1 h-3.5 w-3.5" />{t('k_17b766b91d')}
          </Button>
        )}
        <Button size="sm" variant="ghost" className="h-7 text-xs" onClick={load}>{t("k_38108eaa1d")}</Button>
        <Button size="sm" variant="ghost" className="h-7 w-7 p-0" title={fullscreen ? t('k_49041f2450') : t('k_93c44f6b1b')}
          onClick={() => setFullscreen((f) => !f)}>
          {fullscreen ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
        </Button>
      </div>
      {/* 预算截断必须显式说：后端 nodes[:limit] 砍掉的量由响应带回，不提示的话
          「预算装不下」与「本模型就只有这些」在图上长得一模一样。 */}
      {(truncatedNodes > 0 || truncatedEdges > 0) && (
        <div
          data-testid="graph-truncated-notice"
          className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b bg-amber-500/10 px-2 py-1.5 text-[11px] text-amber-700 dark:text-amber-400"
        >
          {truncatedNodes > 0 && (
            <span>{t('k_45d81de5b8', { p0: truncatedNodes, p1: droppedSummary })}</span>
          )}
          {truncatedEdges > 0 && (
            <span>{t('k_bdbbc545e8', { p0: truncatedEdges })}</span>
          )}
        </div>
      )}
      {sparqlOpen && (
        <div className="shrink-0 space-y-1.5 border-b bg-muted/20 px-2 py-2">
          <div className="text-[11px] text-muted-foreground">
            {t('k_5d09bbbdce')}
            <span className="ml-1 font-mono">{t('k_6f05040d28', { p0: `ds:${graphDs}` })}</span>
          </div>
          <div className="flex flex-wrap items-center gap-1">
            {sparqlExamples.map((ex) => (
              <button key={ex.label} type="button" onClick={() => setSparqlQ(ex.query)}
                className="rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-muted hover:text-foreground">
                {ex.label}
              </button>
            ))}
          </div>
          <Textarea
            className="h-24 font-mono text-[11.5px] leading-[18px]"
            placeholder={t('k_5b833f3d46')}
            value={sparqlQ}
            onChange={(e) => setSparqlQ(e.target.value)}
          />
          <div className="flex flex-wrap items-center gap-1.5">
            <Button size="sm" className="h-7 px-2 text-xs" onClick={runSparql}
              disabled={sparqlRunning || !sparqlQ.trim()}>
              {sparqlRunning
                ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
                : <Search className="mr-1 h-3.5 w-3.5" />}
              {t('k_43f19d8295')}
            </Button>
            <Button size="sm" variant="outline" className="h-7 px-2 text-xs" onClick={clearHighlight}
              disabled={!highlightIds.size && !offGraph.length && !sparqlErr}>
              {t('k_f75bf97411')}
            </Button>
            {sparqlErr && <span className="text-[11px] text-destructive">{sparqlErr}</span>}
          </div>
          {sparqlRan && !sparqlErr && (
            <div className="space-y-1">
              <div className="text-[11px] text-muted-foreground">
                {t('k_9fb69dc836', {
                  p0: hitTotal, p1: highlightIds.size, p2: routeEdgeCount, p3: offGraph.length,
                })}
              </div>
              {!hitTotal && (
                <div className="text-[11px] text-amber-600">{t('k_49eb10c77a')}</div>
              )}
              {!!sparqlTruncated && (
                <div className="text-[11px] text-amber-600">
                  {t('k_dc7b5c6aa5', { p0: sparqlTruncated })}
                </div>
              )}
              {!!offGraph.length && (
                <div className="rounded border border-amber-500/40 bg-amber-500/5 px-2 py-1">
                  <div className="text-[11px] text-amber-600">{t('k_a5e3ee032b')}</div>
                  <div className="mt-1 flex max-h-20 flex-wrap gap-1 overflow-auto">
                    {offGraph.slice(0, 60).map((id) => (
                      <span key={id} title={id}
                        className="rounded bg-muted px-1.5 py-0.5 text-[10.5px] leading-tight">
                        {offGraphLabels[id] || t('k_3d44fb84a6')}
                      </span>
                    ))}
                    {offGraph.length > 60 && (
                      <span className="text-[10.5px] text-muted-foreground">… +{offGraph.length - 60}</span>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}
      <div className="flex-1 relative min-h-0">
        {stale && (
          <div className="absolute inset-0 z-10 flex items-center justify-center pointer-events-none">
            <div className="text-center text-sm text-muted-foreground bg-card/80 border rounded-lg px-6 py-4">
              {isBusiness && !showAllBusiness && modelId ? t('k_3ab2e7b8ab') : t('k_72fd239464')}
              <div className="text-xs mt-1">{t('k_1bbd64f226', { p0: isBusiness && modelId ? t('k_44883ea5c1') : '' })}</div>
            </div>
          </div>
        )}
        {/* viewMode=edit 仅为开启节点拖拽; 无 onConnect 落库, 连线不会持久化 */}
        <KnowledgeGraphView
          graphType={view}
          viewMode="edit"
          isLoading={loading}
          onNodeSelect={(n) => setSelected(n)}
          highlightIds={highlightIds}
          onClearHighlight={clearHighlight}
        />
        {/* 节点详情面板 */}
        {selected && (
          <div className="absolute right-2 top-2 bottom-2 z-20 w-80 bg-card/95 backdrop-blur border rounded-lg shadow-xl flex flex-col">
            <div className="flex items-center gap-2 px-3 py-2 border-b shrink-0">
              <Badge variant="outline" className="text-[10px] shrink-0"
                style={{ color: NODE_CONFIG[selected.label]?.color, borderColor: NODE_CONFIG[selected.label]?.color }}>
                {NODE_CONFIG[selected.label]?.label || selected.label}
              </Badge>
              {navStack.length > 0 && (
                <button className="text-[11px] text-muted-foreground hover:text-foreground"
                  onClick={() => setNavStack((stk) => {
                    const prev = stk[stk.length - 1];
                    if (prev) setSelected(prev);
                    return stk.slice(0, -1);
                  })}>
                  {t('k_11d0241540')}
                </button>
              )}
              <button className="ml-auto text-muted-foreground hover:text-foreground"
                onClick={() => { setSelected(null); setNavStack([]); }}>
                <X className="h-4 w-4" />
              </button>
            </div>
            <ScrollArea className="flex-1">
              <div className="p-3 space-y-3 text-xs">
                {/* 标题完整显示：规则节点的标题就是规则内容，truncate 会把「这条规则说什么」截没 */}
                <div className="text-sm font-medium break-words leading-snug" title={selected.id}>
                  {nodeTitle(selected)}
                </div>
                {(selected.properties?.comment || selected.properties?.description) && (
                  <p className="text-muted-foreground leading-relaxed break-words">
                    {String(selected.properties?.comment || selected.properties?.description)}
                  </p>
                )}
                {/* 节点具体内容（步骤序号/产出/消耗/规则类型/触发时机…）：代号只作次要信息 */}
                {selectedRows.length > 0 && (
                  <dl className="space-y-1.5">
                    {selectedRows.map((row) => (
                      <div key={row.key} className="grid grid-cols-[auto_1fr] gap-x-2">
                        <dt className="text-[11px] text-muted-foreground whitespace-nowrap">{row.label}</dt>
                        <dd className="break-words">{row.value}</dd>
                      </div>
                    ))}
                  </dl>
                )}
                {detailSections.map((sec) => (
                  <div key={sec.type}>
                    <div className="mb-1 flex items-center gap-1.5 text-[11px] text-muted-foreground">
                      <span className="h-2 w-2 rounded-full"
                        style={{ background: NODE_CONFIG[sec.type]?.color || '#94a3b8' }} />
                      {NODE_CONFIG[sec.type]?.label || sec.type}
                      <span className="text-muted-foreground/70">{sec.items.length}</span>
                    </div>
                    <div className="flex flex-wrap gap-1">
                      {sec.items.map((it) => (
                        <button key={it.id} type="button" title={it.id}
                          onClick={() => {
                            setNavStack((stk) => [...stk, selected]);
                            setSelected({ id: it.node.id, label: it.node.label, properties: it.node.properties });
                          }}
                          className="rounded bg-muted px-1.5 py-0.5 text-[11px] leading-tight text-left hover:bg-muted-foreground/20">
                          {it.label}
                        </button>
                      ))}
                    </div>
                  </div>
                ))}
                {detailSections.length === 0 && (
                  <div className="text-muted-foreground">该节点暂无关联明细</div>
                )}
                {/* 显式提示：属性明细未加载时不能装作“这个对象没有属性” */}
                {selected.label === 'Object' && !showProps && (
                  <div className="text-[11px] text-amber-600">
                    属性明细未加载：打开上方「显示属性」后刷新，即可看到该对象的全部属性。
                  </div>
                )}
              </div>
            </ScrollArea>
          </div>
        )}
      </div>
    </div>
  );
}

interface TagDef { id: number; name: string; color?: string; entity_type?: string }
interface TagValue { entity_id: string; value?: string }

export function ObjectTagsTab({ objects }: { objects: { key: string; display_name?: string; primary_table?: string }[] }) {
  const { t } = useTranslation('ui');
  const [tags, setTags] = useState<TagDef[]>([]);
  const [values, setValues] = useState<Record<number, TagValue[]>>({});
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await client.get('/tags', { params: { page: 1, size: 200 } });
      const list: TagDef[] = data?.items || data || [];
      setTags(list);
      const entries = await Promise.all(list.map(async (t) => {
        try {
          const { data: vals } = await client.get(`/tags/${t.id}/values`);
          return [t.id, (Array.isArray(vals) ? vals : vals?.items || []) as TagValue[]] as const;
        } catch {
          return [t.id, [] as TagValue[]] as const;
        }
      }));
      setValues(Object.fromEntries(entries));
    } catch {
      setTags([]);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  // 对象 ← 标签: 以 primary_table 匹配 entity_id(打标实体为物理表, 与血缘一致)
  const tagsOf = (tableName?: string): TagDef[] => {
    if (!tableName) return [];
    const tn = tableName.toLowerCase();
    return tags.filter((t) => (values[t.id] || []).some(
      (v) => String(v.entity_id || '').toLowerCase() === tn));
  };
  const usedTagIds = new Set<number>();
  objects.forEach((o) => tagsOf(o.primary_table).forEach((t) => usedTagIds.add(t.id)));
  const unusedTags = tags.filter((t) => !usedTagIds.has(t.id));

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <div className="text-sm text-muted-foreground">
          {t('k_c2d2d88ff9')}
        </div>
        <Button size="sm" variant="outline" onClick={load} disabled={loading}>
          {loading ? t('k_300ee3dee4') : t('k_38108eaa1d')}
        </Button>
      </div>
      <ScrollArea className="h-[55vh]">
        <div className="space-y-2 pr-3">
          {objects.map((o) => {
            const ts = tagsOf(o.primary_table);
            return (
              <div key={o.key} className="flex items-center gap-3 border rounded-lg px-3 py-2">
                <div className="min-w-0 w-52">
                  <div className="text-sm font-medium truncate">{o.display_name || o.key}</div>
                  <div className="text-[11px] font-mono text-muted-foreground truncate">{o.primary_table || t('k_66fa310a42')}</div>
                </div>
                <div className="flex flex-wrap gap-1">
                  {ts.length ? ts.map((t) => (
                    <Badge key={t.id} variant="outline" className="text-[11px]"
                      style={t.color ? { borderColor: t.color, color: t.color } : undefined}>
                      <TagIcon className="h-3 w-3 mr-1" />{t.name}
                    </Badge>
                  )) : <span className="text-xs text-muted-foreground">—</span>}
                </div>
              </div>
            );
          })}
          {!objects.length && <div className="text-sm text-muted-foreground">{t("k_27d5e9e589")}</div>}
        </div>
      </ScrollArea>
      {unusedTags.length > 0 && (
        <div className="text-xs text-muted-foreground border-t pt-2">
          {t('k_659a89487f')}
          {unusedTags.slice(0, 12).map((t) => (
            <Badge key={t.id} variant="outline" className="ml-1 text-[10px] font-normal">{t.name}</Badge>
          ))}
          {unusedTags.length > 12 && t('k_674c56abd3', { p0: unusedTags.length })}
        </div>
      )}
    </div>
  );
}

/** 图谱/知识库同步状态徽章（本体建模工具栏，只读 30s 轮询）。
 *
 * 口径全来自服务端 /sync-status：比对哪张命名图由 graph_target_for_model 定，
 * 目标知识库清单由 sync_targets_for_model 定。徽章只负责把“比对的是什么 / 同步到哪”说人话：
 * · “滞后”不是错误，是**图里的对象比模型少**（模型改过而图未重建），处置就是点「图谱生成」；
 * · 知识库面直接带目标库名（不只给“已同步”，也不露裸 id）；
 * · 源本体按设计不做 RAG（不入知识库），不能当故障黄点吓人。
 */
export function SyncBadges({ modelId, refreshKey, kind }: {
  modelId: number; refreshKey?: number; kind?: string;
}) {
  const { t } = useTranslation('ui');
  const [st, setSt] = useState<{
    graph: { state: string; classes?: number; objects?: number; graph_datasource_id?: number };
    kb: {
      state: string; error?: string; targets?: number; target_names?: string[]; synced_at?: string;
      /** P0-3：逐目标库水位明细（多库扇出时部分失败必须可见） */
      details?: { kb_id?: number; name: string; state: string; error?: string; synced_at?: string }[];
    };
  } | null>(null);

  useEffect(() => {
    let cancelled = false;
    const fetch_ = async () => {
      try {
        const { data } = await client.get(`/catalog/ontology/models/${modelId}/sync-status`);
        if (!cancelled) setSt(data);
      } catch {
        if (!cancelled) setSt(null);
      }
    };
    fetch_();
    const timer = setInterval(fetch_, 30000);   // 图谱/知识库为异步级联, 30s 轮询回显
    return () => { cancelled = true; clearInterval(timer); };
  }, [modelId, refreshKey]);

  if (!st) return null;
  const g = st.graph, k = st.kb;
  const dot = (ok: boolean, warn?: boolean) =>
    <span className={`inline-block w-2 h-2 rounded-full ${ok ? 'bg-green-500' : warn ? 'bg-amber-500' : 'bg-gray-400'}`} />;
  const gOk = g.state === 'synced', gWarn = g.state === 'lagging' || g.state === 'unreachable';
  const gLabel = ({
    synced: t('k_8bf97a5b00'),
    // 方向写清：旧文案“滞后 1/4”看不出谁多谁少
    lagging: t('k_adce72ea39', { p0: g.classes ?? 0, p1: g.objects ?? 0 }),
    absent: t('k_da3b420e78'), draft: t('k_be8adfb9d2'), unreachable: t('k_62329246b2'),
  } as Record<string, string>)[g.state] || g.state;
  const gNeedRebuild = g.state === 'lagging' || g.state === 'absent';
  const gTip = [
    g.graph_datasource_id == null ? '' : t('k_f9e44fab1d', { p0: g.graph_datasource_id }),
    t('k_946c362890', { p0: g.classes ?? 0, p1: g.objects ?? 0 }),
    g.state === 'lagging'
      ? t('k_77aaa7dfb8')
      : g.state === 'absent' ? t('k_1cb4c155dd') : '',
  ].filter(Boolean).join(t('k_c4530db333'));

  const kTargets = k.target_names || [];
  const kDetails = k.details || [];
  // P5：已绑但不可用的目标库（已删/停用/非 qmind/无 notebook）与失败同权，不遮掩成已同步
  const kFailed = kDetails.filter(d => d.state === 'failed' || d.state === 'unavailable');
  const kOk = k.state === 'success';
  // 源本体不参与 RAG 上云 = 按设计，不算缺口（旧口径会把它当“未开启同步”让人以为坏了）
  const kByDesign = (k.state === 'no_kb' || k.state === 'no_kb_bound') && kind === 'source';
  const kWarn = k.state === 'failed' || k.state === 'partial' || k.state === 'no_kb_bound';
  const kStateLabel = ({
    success: t('k_8bf97a5b00'),
    // 多库部分失败：点名失败的库，不把“2 成 1 败”说成整行已同步
    partial: t('ontologyKbSyncPartial', {
      p0: kFailed.map(d => d.name).join(' / ') || t('k_3e3c8068bb'),
    }),
    failed: k.error ? t('k_393a572a31', { p0: k.error.slice(0, 30) }) : t('k_3e3c8068bb'),
    pending: t('k_a0bf20e813'), removed: t('k_0a6667596a'),
    no_kb: kByDesign ? t('k_1e1bbcbf03') : t('k_809437f4f5'),
    no_kb_bound: kByDesign ? t('k_1e1bbcbf03') : t('k_8413f6bfac'),
  } as Record<string, string>)[k.state] || k.state;
  const kLabel = kStateLabel + (kTargets.length
    ? ` → ${kTargets[0]}${kTargets.length > 1 ? ' ' + t('k_674c56abd3', { p0: kTargets.length }) : ''}` : '');
  const kDetailState = ({
    success: t('k_8bf97a5b00'),
    failed: t('k_3e3c8068bb'),
    unavailable: t('ontologyKbTargetUnavailable'),
    pending: t('k_a0bf20e813'),
    removed: t('k_0a6667596a'),
  } as Record<string, string>);
  const kDetailLines = kDetails.map(d =>
    t('ontologyKbSyncTargetLine', {
      p0: d.name,
      p1: (kDetailState[d.state] || d.state) + (d.error ? `（${d.error.slice(0, 40)}）` : ''),
    }));
  const kTip = [
    kTargets.length ? t('k_c053f6447d', { p0: kTargets.join(' / ') })
      : (kByDesign ? t('k_855629ef9a') : t('k_ec91548961')),
    ...kDetailLines,
    k.synced_at ? t('k_5b7c452524', { p0: k.synced_at }) : '',
    k.error ? t('k_3cbd8ca072', { p0: k.error }) : '',
  ].filter(Boolean).join(t('k_c4530db333'));
  return (
    <span className="flex items-center gap-2 text-[11px] text-muted-foreground">
      <span className="flex items-center gap-1" title={gTip}>
        {dot(gOk, gWarn)}{t('k_34778e2933')} {gLabel}
        {gNeedRebuild && <span className="text-amber-600">{t("k_10faa62c5c")}</span>}
      </span>
      <span className="flex items-center gap-1" title={kTip}>
        {/* 状态点必须是 JSX 节点，不能当 i18n 插值：模板字符串化后会渲染成 [object Object] */}
        {dot(kOk, kWarn)}{t('k_a2e0483367', { p0: '', p1: kLabel })}
      </span>
    </span>
  );
}

/** Network 图标 re-export, 供页签使用 */
export { Network };

/** M2/M3/M4 建模声明解析（行为/规则/场景/状态流转各自独立页签共用）。 */
type M234Doc = {
  objects?: {
    key?: string; display_name?: string;
    actions?: { key?: string; label?: string; effect?: string; nature?: string; read_only?: boolean;
      risk?: string; requires_approval?: boolean; affects?: string[] }[];
    properties?: { name?: string; column?: string; enum?: Record<string, string> | string[] }[];
    /** 规范形态：同一对象可有多个相互独立的状态维度，用 dimension 区分 */
    state_machines?: (StateMachine | null)[];
    /** 存量单维度简写（后端仍接受，视为 dimension 为空的那一项）；与 state_machines 并存会被判 error */
    state_machine?: StateMachine;
  }[];
  rules?: { key?: string; type?: string; statement?: string; source?: string; enforcement?: { subject?: string; action?: string; level?: string; applies_to?: string[] } }[];
  scenarios?: { key?: string; title?: string; goal?: string; uses_objects?: string[]; uses_actions?: string[]; uses_rules?: string[]; eval_seed?: string[];
    /** 任务流（有序步骤）。类型给 any：结构非法（非数组 / 步骤非对象）时服务端判 error，
     *  这里必须能原样读到并显式暴露，不能因为类型收窄而在读取时静默丢。 */
    flow?: any;
    route?: { sources?: { source_ontology?: string; datasource_name?: string; object_keys?: string[] }[]; join_hint?: string } }[];
};

/** 一条状态迁移（状态机 transitions[]）。from/to 一律用枚举**业务标签**。 */
type StateTransition = {
  key?: string; from?: string; to?: string; trigger?: string; condition?: string;
  reversible?: boolean; by_action?: string;
};

/** 显式状态字典项：初始态可能没有入边、终态可能没有出边，只看 transitions 会把它们整条丢掉。 */
type StateItem = { name?: string; meaning?: string; is_initial?: boolean };

/**
 * 一个状态维度（与后端 `ontology_service.validate_state_machines` 同契约）：
 * - `property` 单属性形态：状态名必须落在该属性的枚举业务标签内；
 * - `properties[]` **组合派生**形态：状态由多个属性共同决定（如「是否已发布」×「状态」→ 待发布/已发布/已停用），
 *   这类状态不是任何单属性的枚举值，所以必须另带 `derivation` 说明组合规则；
 * - 二者互斥（并存 → 服务端 error）；组合派生缺 derivation → 服务端 error。
 */
type StateMachine = {
  dimension?: string;
  property?: string;
  properties?: string[];
  derivation?: string;
  states?: StateItem[];
  transitions?: StateTransition[];
};

/**
 * 归一对象级状态机（与后端 `_iter_state_machines` 同口径）：
 * `state_machines[]` 为规范形态，存量单数 `state_machine` 视为 dimension 为空的那一项。
 *
 * 结构非法的项（数组里混进非对象）**保留为 null 而不是静默丢弃** —— 服务端会判 error，
 * 前端若悄悄滤掉，保存时就会把它整条抹掉（no-silent-degradation）。
 */
function readStateMachines(o: any): { items: (StateMachine | null)[]; hasLegacy: boolean } {
  const items: (StateMachine | null)[] = [];
  const raw = o?.state_machines;
  if (Array.isArray(raw)) {
    for (const s of raw) {
      items.push(s && typeof s === 'object' && !Array.isArray(s) ? (s as StateMachine) : null);
    }
  }
  const legacy = o?.state_machine;
  const hasLegacy = !!legacy && typeof legacy === 'object' && !Array.isArray(legacy);
  if (hasLegacy) items.push(legacy as StateMachine);
  return { items, hasLegacy };
}

/** 状态机流转的属性业务名清单（归一 `property` / `properties`，与后端 `_sm_props` 同口径）。 */
function smPropNames(sm: StateMachine | null | undefined): string[] {
  const out: string[] = [];
  for (const p of (sm?.properties || [])) {
    const n = String(p || '').trim();
    if (n && !out.includes(n)) out.push(n);
  }
  const single = String(sm?.property || '').trim();
  if (single && !out.includes(single)) out.push(single);
  return out;
}

/** 组合派生态：流转状态由多个属性共同决定（不是任何单属性的枚举值）。 */
function smIsComposite(sm: StateMachine | null | undefined): boolean {
  return smPropNames(sm).length > 1;
}

/**
 * 会上云渲染的属性业务名（与后端 `ontology_service._renderable_prop_names` 同口径）：
 * 无业务名、或业务名照搬物理列名的属性不渲染 —— 状态机与 affects 只能引用这些，
 * 否则服务端校验判悬空（宁阻断勿悬空）。
 */
function renderablePropNames(obj: any): string[] {
  return (obj?.properties || [])
    .filter((p: any) => {
      const biz = String(p?.name || '').trim();
      const col = String(p?.column || '').trim().split('.').pop() || '';
      return !!biz && biz !== col;
    })
    .map((p: any) => String(p.name).trim());
}

/** 该属性枚举的业务标签（`{code: label}` 取 value，list 取元素；与后端 `_prop_enum_labels` 同口径）。 */
function propEnumLabels(obj: any, propName: string): string[] {
  const p = (obj?.properties || []).find((x: any) => String(x?.name || '').trim() === propName);
  const e = p?.enum;
  if (Array.isArray(e)) return e.map((v: any) => String(v).trim()).filter(Boolean);
  if (e && typeof e === 'object') return Object.values(e).map((v: any) => String(v).trim()).filter(Boolean);
  return [];
}

/** M2/M3/M4 解析结果：展示用 doc（对象字段名已归一）+ 无法展示的对象清单。 */
type M234Parsed = { doc: M234Doc | null; issues: DocObjectIssue[] };

function parseM234(jsonContent: string): M234Parsed {
  try {
    const doc = JSON.parse(jsonContent || '{}');
    // 存量源本体 doc 用旧字段名（object_key/name）：在读取边界补齐 key/display_name，
    // 否则对象下拉与标签会渲染出 undefined（只适配展示，不改写保存内容）
    let issues: DocObjectIssue[] = [];
    if (Array.isArray(doc?.objects)) {
      const norm = normalizeDocObjects(doc.objects);
      doc.objects = norm.objects;
      // 被剔除的元素必须点名：否则它的建模声明在本页静默消失、左侧计数也对不上（no-silent-degradation）
      issues = norm.issues;
    }
    return { doc: doc as M234Doc, issues };
  } catch {
    return { doc: null, issues: [] };
  }
}

const ruleBadge = (type?: string) =>
  type === 'permission' ? t('k_95f4519aab') : type === 'metric_constraint' ? t('k_3402b1c79a')
    : type === 'business_constraint' ? t('k_705ff04956') : type === 'quality' ? t('k_e974beee2d') : (type || t('k_ed904c685a'));

function M234Empty({ hint }: { hint: string }) {
  return <div className="p-4 text-sm text-muted-foreground">{hint}</div>;
}

/** mutate 的中止原因：false=已在上方报错条点名的结构非法；'not_found'=写入口没定位到对象。 */
type EditAbort = false | 'not_found';

/**
 * 编辑落库统一入口：mutate 改 doc，onSave 走 ontologyApi.save（save_draft 级联重建派生物）。
 * mutate 返回中止原因时**不发保存**——否则会把内容没变的整份 doc 提交上去，
 * 前端照常提示「保存成功」而改动实际丢了（假成功）。
 */
function applyEdit(jsonContent: string, mutate: (doc: any) => EditAbort | void,
  onSave: (next: string) => void): EditAbort | true {
  let doc: any;
  try {
    doc = JSON.parse(jsonContent || '{}');
  } catch {
    return false;
  }
  const aborted = mutate(doc);
  // `false` 也是中止（结构非法项已在上方报错）：写成 `if (aborted)` 会把它当放行 → 又发一次未变更的保存
  if (aborted !== undefined) return aborted;
  onSave(JSON.stringify(doc, null, 2));
  return true;
}

/**
 * 在**原始** doc 里按对象身份取对象（与读边界 `normalizeDocObjects` 同一口径）。
 * 历史缺陷：写入口按 `o.key === key` 匹配，存量 doc 只有 `object_key` → 永远找不到 →
 * 弹窗照常关闭、还发一次内容没变的保存并提示成功。找不到返回 null，由调用方显式报错。
 */
function rawObject(d: any, key: string): any | null {
  const items = Array.isArray(d?.objects) ? d.objects : [];
  const i = findObjectIndex(items, key);
  return i >= 0 ? items[i] : null;
}

/** 无法展示的对象（不是对象 / 缺身份）：必须点名，否则它的建模声明在本页静默消失、左侧计数也对不上。 */
function ObjectIssuesBanner({ issues }: { issues: DocObjectIssue[] }) {
  if (!issues.length) return null;
  return (
    <div className="mb-3 flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-2 text-xs text-destructive">
      <AlertTriangle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
      <span>{t('k_c0d45135f7', { p0: issues.length, p1: issues.map((i) => `objects[${i.index}]`).join('、') })}</span>
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1">
      <Label className="text-xs">{label}</Label>
      {children}
    </div>
  );
}

/** 表单分节：小标题 + 提示，把长表单按语义分组（避免平铺刷屏）。 */
function FormSection({ title, hint, children }: { title: string; hint?: string; children: React.ReactNode }) {
  return (
    <div className="space-y-2 border-t pt-2.5">
      <div className="flex items-baseline gap-2">
        <span className="text-xs font-medium">{title}</span>
        {hint && <span className="text-[10px] text-muted-foreground">{hint}</span>}
      </div>
      <div className="space-y-2">{children}</div>
    </div>
  );
}

/** 条目卡片右上角的编辑/删除操作（与其他模块一致）。 */
// ── 业务本体路由（路由索引层）─────────────────────────────────────
// 业务本体对象只留概念 + route（指向源本体），物理绑定唯一在源本体；
// 源本体/对象一律用选择框选（ui-resource-display：显示 name，不手输 id）。

export type RouteValue = {
  mode: 'source' | 'object_filter';
  source_ontology: string;
  datasource_name?: string;
  object_key?: string;
  filter_hints?: { dimension: string; examples: string[] }[];
};

/** active 源本体清单（名称稳定键；选项显示 name） */
function useSourceOntologies() {
  const [sources, setSources] = useState<{ name: string; id: number }[]>([]);
  useEffect(() => {
    ontologyApi.list().then((r) => {
      setSources((r.data.items || [])
        .filter((m) => m.status === 'active' && m.kind !== 'system')
        .map((m) => ({ name: m.name, id: m.id })));
    }).catch(() => setSources([]));
  }, []);
  return sources;
}

/** 对象/场景的路由编辑器：选目标源本体（+可选源对象 +源内过滤提示） */
function RouteEditor({ value, onChange }: { value: RouteValue; onChange: (v: RouteValue) => void }) {
  const { t } = useTranslation('ui');
  const sources = useSourceOntologies();
  const [srcObjects, setSrcObjects] = useState<{ key: string; label: string }[]>([]);

  // 选源后懒加载其对象清单与数据源名（对象选择框的选项来源）
  useEffect(() => {
    const src = sources.find((s) => s.name === value.source_ontology);
    if (!src) { setSrcObjects([]); return; }
    let cancelled = false;
    ontologyApi.get(src.id).then((r) => {
      if (cancelled) return;
      let doc: any = {};
      try { doc = JSON.parse(r.data.json_content || '{}'); } catch { /* 非法 JSON：对象选项留空 */ }
      setSrcObjects(normalizeDocObjects(doc.objects || []).objects
        .map((o: any) => ({ key: o.key, label: o.display_name || o.key })));
      const dsName = String(doc.datasource_name || '');
      if (dsName && dsName !== (value.datasource_name || '')) {
        onChange({ ...value, datasource_name: dsName });
      }
    }).catch(() => setSrcObjects([]));
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value.source_ontology, sources]);

  const hints = value.filter_hints || [];
  const setHints = (next: { dimension: string; examples: string[] }[]) =>
    onChange({ ...value, filter_hints: next });

  return (
    <div className="space-y-3">
      <Field label={t("k_ddea5353a7")}>
        <Select value={value.mode} onValueChange={(v) => onChange({ ...value, mode: v as RouteValue['mode'] })}>
          <SelectTrigger><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="source">{t("k_a0b36e2428")}</SelectItem>
            <SelectItem value="object_filter">{t('k_4cf8e8301d')}</SelectItem>
          </SelectContent>
        </Select>
      </Field>
      <Field label={t("k_5444af3edb")}>
        <Select value={value.source_ontology || undefined}
          onValueChange={(v) => onChange({ ...value, source_ontology: v, object_key: undefined })}>
          <SelectTrigger><SelectValue placeholder={sources.length ? t('k_ee05d3489d') : t('k_d922dcc2f6')} /></SelectTrigger>
          <SelectContent>
            {sources.map((s) => <SelectItem key={s.id} value={s.name}>{s.name}</SelectItem>)}
          </SelectContent>
        </Select>
      </Field>
      {value.mode === 'object_filter' && (
        <Field label={t("k_6092a35eee")}>
          <Select value={value.object_key || undefined}
            onValueChange={(v) => onChange({ ...value, object_key: v })}>
            <SelectTrigger><SelectValue placeholder={value.source_ontology ? (srcObjects.length ? t('k_921996ff91') : t('k_f4e691ac5a')) : t('k_54dfdbbc8f')} /></SelectTrigger>
            <SelectContent>
              {srcObjects.map((o) => <SelectItem key={o.key} value={o.key}>{o.label}</SelectItem>)}
            </SelectContent>
          </Select>
        </Field>
      )}
      <Field label={t('k_751208caa8')}>
        {hints.map((h, i) => (
          <div key={i} className="flex gap-2 mb-1">
            <Input placeholder={t("k_0551151d1e")} value={h.dimension}
              onChange={(e) => { const next = [...hints]; next[i] = { ...h, dimension: e.target.value }; setHints(next); }} />
            <Input placeholder={t("k_039e26f365")} value={(h.examples || []).join(',')}
              onChange={(e) => { const next = [...hints]; next[i] = { ...h, examples: e.target.value.split(',').map((x) => x.trim()).filter(Boolean) }; setHints(next); }} />
            <Button variant="outline" size="sm" onClick={() => setHints(hints.filter((_, j) => j !== i))}>{t("k_38cadf487e")}</Button>
          </div>
        ))}
        <Button variant="outline" size="sm"
          onClick={() => setHints([...hints, { dimension: '', examples: [] }])}>{t('k_6fa78c155f')}</Button>
      </Field>
    </div>
  );
}

function ItemOps({ onEdit, onDelete }: { onEdit: () => void; onDelete: () => void }) {
  return (
    <div className="flex items-center gap-1 ml-auto shrink-0">
      <Button variant="ghost" size="icon" className="h-7 w-7" title={t("k_a7f814c0a4")} onClick={onEdit}>
        <Pencil className="h-3.5 w-3.5" />
      </Button>
      <Button variant="ghost" size="icon" className="h-7 w-7 text-destructive" title={t("k_3755f56f2f")} onClick={onDelete}>
        <Trash2 className="h-3.5 w-3.5" />
      </Button>
    </div>
  );
}

/** 页签工具条：标题 + 新建按钮（与业务术语模块同款交互）。 */
function TabToolbar({ title, count, unit, onCreate, createLabel }: {
  title: string; count: number; unit: string; onCreate?: () => void; createLabel: string;
}) {
  return (
    <div className="flex items-center gap-2 mb-3">
      <Badge variant="outline">{title}</Badge>
      <span className="text-sm font-medium">{count} {unit}</span>
      {onCreate && <Button size="sm" className="ml-auto" onClick={onCreate}>
        <Plus className="h-4 w-4 mr-1" />{createLabel}
      </Button>}
    </div>
  );
}

/** 多选小件：checkbox 群（对象/行为/规则选择用，选项显示业务名，右侧小字技术键值）。 */
function CheckList({ options, value, onChange, empty }: {
  options: { value: string; label: string }[]; value: string[];
  onChange: (v: string[]) => void; empty: string;
}) {
  if (!options.length) return <div className="text-xs text-muted-foreground">{empty}</div>;
  return (
    <div className="max-h-36 overflow-y-auto overflow-x-hidden border rounded-md p-2 space-y-0.5">
      {options.map((o) => (
        <label key={o.value} className="flex items-center gap-2 text-xs cursor-pointer min-w-0 py-0.5">
          <input
            type="checkbox"
            className="shrink-0"
            checked={value.includes(o.value)}
            onChange={(e) => onChange(e.target.checked
              ? [...value, o.value]
              : value.filter((x) => x !== o.value))}
          />
          <span className="flex-1 min-w-0 truncate" title={o.label}>{o.label}</span>
          <span className="shrink-0 max-w-[45%] truncate text-right font-mono text-[10px] text-muted-foreground" title={o.value}>{o.value}</span>
        </label>
      ))}
    </div>
  );
}

/** M2 行为页签：对象级分析/操作行为（支持新建/编辑/删除，落库走 save_draft 级联）。 */
export function ModelActionsTab({ jsonContent, onSave, readonly = false }: { jsonContent: string; onSave: (next: string) => void; readonly?: boolean }) {
  const { t } = useTranslation('ui');
  const { doc, issues } = parseM234(jsonContent);
  const [editing, setEditing] = useState<null | {
    mode: 'create' | 'edit'; origKey?: string; objectKey: string; key: string;
    label: string; effect: string; nature: 'static' | 'dynamic'; affects: string[];
    read_only: boolean; risk: string; requires_approval: boolean;
  }>(null);

  if (!doc) return <M234Empty hint={t('k_0814573a76')} />;
  const objects = doc.objects || [];
  const actionsByObj = objects
    .map((o) => ({ obj: o, acts: o.actions || [] }))
    .filter((x) => x.acts.length > 0);
  const totalActs = actionsByObj.reduce((n, x) => n + x.acts.length, 0);
  const editingObj = editing ? objects.find((o) => o.key === editing.objectKey) : undefined;
  const affectOptions = renderablePropNames(editingObj).map((n) => ({ value: n, label: n }));

  const submit = () => {
    if (readonly) return;
    if (!editing || !editing.key.trim() || !editing.objectKey) return;
    const res = applyEdit(jsonContent, (d) => {
      const obj = rawObject(d, editing.objectKey);
      if (!obj) return 'not_found';
      obj.actions = obj.actions || [];
      const payload: any = {
        key: editing.key.trim(), label: editing.label.trim() || editing.key.trim(),
        effect: editing.effect.trim(), nature: editing.nature,
        ...(editing.affects.length ? { affects: editing.affects } : { affects: undefined }),
      };
      // 执行契约字段只属于 dynamic；static 携带它们 = 「看起来可执行」的假动作（服务端拒），
      // 所以改回 static 时一并剥掉（否则 doc 永远存不进去）。
      if (editing.nature === 'dynamic') {
        payload.read_only = editing.read_only;
        payload.requires_approval = editing.read_only ? false : editing.requires_approval;
        if (!editing.read_only) payload.risk = editing.risk || 'medium';
      }
      const stripExec = (a: any) => {
        const next = { ...a, ...payload };
        if (editing.nature === 'static') {
          for (const f of ['read_only', 'risk', 'requires_approval', 'perm_code', 'required_perm_codes',
            'channel', 'executor_ref', 'qualified_name', 'tool_name', 'input_schema', 'output_schema',
            'params_schema', 'idempotency', 'timeout_ms', 'auto_executable', 'human_entry_ref',
            'error_codes', 'contract_digest']) delete next[f];
        }
        if (next.affects === undefined) delete next.affects;
        return next;
      };
      if (editing.mode === 'edit' && editing.origKey) {
        const idx = obj.actions.findIndex((a: any) => a.key === editing.origKey);
        if (idx >= 0) obj.actions[idx] = stripExec(obj.actions[idx]);
        else obj.actions.push(payload);
      } else {
        obj.actions.push(payload);
      }
    }, onSave);
    if (res === 'not_found') { toast.error(t('k_15c42ad8e5', { p0: editing.objectKey })); return; }
    setEditing(null);
  };

  const remove = (objKey: string, akey: string) => {
    if (readonly) return;
    if (!window.confirm(t('k_b83544c032', { p0: akey }))) return;
    const res = applyEdit(jsonContent, (d) => {
      const obj = rawObject(d, objKey);
      if (!obj) return 'not_found';
      obj.actions = (obj.actions || []).filter((a: any) => a.key !== akey);
    }, onSave);
    if (res === 'not_found') toast.error(t('k_15c42ad8e5', { p0: objKey }));
  };

  return (
    <ScrollArea className="h-full">
      <div className="p-4">
        <TabToolbar title={t("k_eb4d32abb7")} count={totalActs} unit={t('k_d55ccdf498')}
          createLabel={t('k_d474378d6e')}
          onCreate={readonly ? undefined : () => setEditing({
            mode: 'create', objectKey: objects[0]?.key || '', key: '', label: '',
            effect: '', nature: 'static', affects: [], read_only: true, risk: 'medium', requires_approval: true,
          })} />
        <ObjectIssuesBanner issues={issues} />
        {totalActs === 0 && <M234Empty hint={t('k_b5f73c3b86')} />}
        <div className="space-y-3">
          {actionsByObj.map(({ obj, acts }) => (
            <div key={obj.key} className="border rounded-lg p-3">
              <div className="text-sm font-medium mb-1.5">
                {obj.display_name || obj.key}
                <span className="text-xs text-muted-foreground ml-2">{obj.key}</span>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {acts.map((a) => (
                  <span key={a.key}
                    className="inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-xs"
                    title={a.effect || ''}>
                    {a.label || a.key}
                    {a.nature === 'dynamic' ? (
                      <span className={a.read_only ? 'text-muted-foreground' : 'text-amber-600'}>
                        {a.read_only ? t('k_981506ab42') : t('k_acfe9ff42a', { p0: a.risk ? `(${a.risk})` : '' })}
                      </span>
                    ) : a.nature === 'static' ? (
                      <span className="text-muted-foreground">{t('k_3336180a9f')}</span>
                    ) : (
                      // 性质未声明：服务端校验会拒（不声明就无从判断能不能执行），这里必须看得见
                      <span className="text-amber-600" title={t('k_5f1974b74f')}>{t('k_70274fa695')}</span>
                    )}
                    {!readonly && <>
                    <button className="text-muted-foreground hover:text-foreground" title={t("k_a7f814c0a4")}
                      onClick={() => setEditing({
                        mode: 'edit', origKey: a.key, objectKey: obj.key || '', key: a.key || '',
                        label: a.label || '', effect: a.effect || '',
                        nature: a.nature === 'dynamic' ? 'dynamic' : 'static',
                        affects: [...(a.affects || [])],
                        read_only: !!a.read_only, risk: a.risk || 'medium', requires_approval: !a.read_only,
                      })}>
                      <Pencil className="h-3 w-3" />
                    </button>
                    <button className="text-muted-foreground hover:text-destructive" title={t("k_3755f56f2f")}
                      onClick={() => remove(obj.key || '', a.key || '')}>
                      <Trash2 className="h-3 w-3" />
                    </button>
                    </>}
                  </span>
                ))}
              </div>
            </div>
          ))}
        </div>
      </div>

      <Dialog open={!readonly && !!editing} onOpenChange={(v) => !v && setEditing(null)}>
        <DialogContent className="max-w-md max-h-[88vh] overflow-y-auto overflow-x-hidden">
          <DialogHeader>
            <DialogTitle>{editing?.mode === 'edit' ? t('k_c3f5a25f12') : t('k_d474378d6e')}</DialogTitle>
          </DialogHeader>
          {editing && (
            <div className="space-y-3">
              <Field label={t("k_36c16b14cf")}>
                <Select value={editing.objectKey} disabled={editing.mode === 'edit'}
                  onValueChange={(v) => setEditing({ ...editing, objectKey: v })}>
                  <SelectTrigger><SelectValue placeholder={t("k_0d14cc5e65")} /></SelectTrigger>
                  <SelectContent>
                    {objects.map((o) => (
                      <SelectItem key={o.key} value={o.key || ''}>
                        {o.display_name || o.key}（{o.key}）
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field label={t('k_2cd4bc3642')}>
                <Input value={editing.key} disabled={editing.mode === 'edit'}
                  onChange={(e) => setEditing({ ...editing, key: e.target.value })} />
              </Field>
              <Field label={t("k_e73713fb32")}>
                <Input value={editing.label} placeholder={t("k_46fb65f0fa")}
                  onChange={(e) => setEditing({ ...editing, label: e.target.value })} />
              </Field>
              <Field label={t("k_13e31f54fe")}>
                <Input value={editing.effect} placeholder={t("k_3122d42622")}
                  onChange={(e) => setEditing({ ...editing, effect: e.target.value })} />
              </Field>
              <Field label={t('k_1014d76f3c')}>
                {/* 业务本体当前只能选静态：动态 = 对应可执行能力，而业务执行通道尚未接入
                    （服务端 validate_actions 会拒），给一个必被拒的选项就是空承诺。 */}
                <Select value={editing.nature}
                  onValueChange={(v) => setEditing({ ...editing, nature: v as 'static' | 'dynamic' })}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="static">{t('k_7943cdc1fb')}</SelectItem>
                    <SelectItem value="dynamic" disabled>{t('k_4cb8019c8a')}</SelectItem>
                  </SelectContent>
                </Select>
                <p className="text-[10px] text-muted-foreground">{t('k_738c1b4711')}</p>
              </Field>
              <Field label={t('k_f566acce5c')}>
                <CheckList options={affectOptions} value={editing.affects}
                  onChange={(v) => setEditing({ ...editing, affects: v })}
                  empty={t('k_14f9e0c8cf')} />
              </Field>
              {editing.nature === 'dynamic' && <>
              <div className="flex items-center justify-between">
                <Label className="text-xs">{t("k_1951bd2fb2")}</Label>
                <Switch checked={editing.read_only}
                  onCheckedChange={(v) => setEditing({ ...editing, read_only: v })} />
              </div>
              {!editing.read_only && (
                <>
                  <Field label={t("k_276ce067ea")}>
                    <Select value={editing.risk}
                      onValueChange={(v) => setEditing({ ...editing, risk: v })}>
                      <SelectTrigger><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value="low">{t("k_1c121d6121")}</SelectItem>
                        <SelectItem value="medium">{t("k_83cb9543a4")}</SelectItem>
                        <SelectItem value="high">{t("k_6f6801eb9d")}</SelectItem>
                      </SelectContent>
                    </Select>
                  </Field>
                  <div className="flex items-center justify-between">
                    <Label className="text-xs">{t("k_7d8d066be1")}</Label>
                    <Switch checked={editing.requires_approval}
                      onCheckedChange={(v) => setEditing({ ...editing, requires_approval: v })} />
                  </div>
                </>
              )}
              </>}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditing(null)}>{t("k_4d0b4688c7")}</Button>
            <Button onClick={submit} disabled={!editing?.key.trim()}>{t("k_fadf24dbc5")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </ScrollArea>
  );
}

/**
 * 状态流转页签：对象级 `state_machines[]`（多维度 + 组合派生 + 显式状态字典 + 有序迁移），
 * 落库走 save_draft 级联。
 *
 * 状态机是 static 与 dynamic 动作的**公共语义层**：static 时解释「业务上状态怎么变」（AI 只读做分析），
 * dynamic 时告诉模型「调这个动作会让状态从 A 变到 B」。from/to 一律选枚举**业务标签**（不填码值），
 * 服务端按属性枚举校验值域，悬空引用（属性/动作）激活时硬阻断。
 *
 * 写入一律落规范形态 `state_machines[]`；存量单数 `state_machine` 会被并入数组并删除
 * —— 二者并存服务端判 error，且单数形态装不下多维度/组合派生。
 */
export function ModelStateMachinesTab({ jsonContent, onSave, readonly = false }: { jsonContent: string; onSave: (next: string) => void; readonly?: boolean }) {
  const { t } = useTranslation('ui');
  const { doc, issues } = parseM234(jsonContent);
  const [editing, setEditing] = useState<null | {
    mode: 'create' | 'edit'; objectKey: string; index: number;
    dimension: string; composite: boolean; property: string; properties: string[];
    derivation: string;
    states: { name: string; meaning: string; is_initial: boolean }[];
    transitions: { key?: string; from: string; to: string; trigger: string; condition: string;
      reversible: boolean; by_action: string }[];
  }>(null);

  if (!doc) return <M234Empty hint={t('k_0814573a76')} />;
  const objects = doc.objects || [];
  /** 展平到「一个对象的一个状态维度」粒度；结构非法项保留为 null（fail-loud，不静默丢） */
  const rows = objects.flatMap((o) => readStateMachines(o).items.map((sm, index) => ({
    o, sm, index, hasLegacy: readStateMachines(o).hasLegacy,
  })));
  const brokenRows = rows.filter((r) => r.sm === null);
  const actOptions = objects.flatMap((o) => (o.actions || []).map((a) => ({
    value: a.key || '', label: `${a.label || a.key}（${o.display_name || o.key}）`,
  })));
  const actLabel = (key?: string) => actOptions.find((x) => x.value === key)?.label || key || '';
  const editingObj = editing ? objects.find((o) => o.key === editing.objectKey) : undefined;
  const propOptions = renderablePropNames(editingObj);
  const draftProps = editing ? (editing.composite ? editing.properties : (editing.property ? [editing.property] : [])) : [];
  /** 与后端 `allowed = declared or labels` 同口径：声明了 states 就以它为准，否则回退属性枚举标签 */
  const declaredStates = (editing?.states || []).map((s) => s.name.trim()).filter(Boolean);
  const enumLabels = editing && !editing.composite && editing.property
    ? propEnumLabels(editingObj, editing.property) : [];
  const stateOptions = declaredStates.length ? declaredStates : enumLabels;

  // —— 与 validate_state_machines 同口径的本地校验（服务端仍会再校一遍）——
  const problems: string[] = [];
  if (editing) {
    if (!editing.objectKey) problems.push(t('k_0d14cc5e65'));
    if (!draftProps.length) problems.push(t('k_49896144d4'));
    if (editing.composite && draftProps.length < 2) problems.push(t('k_12c34d4558'));
    if (editing.composite && !editing.derivation.trim()) problems.push(t('k_3ab09c91cd'));
    const others = readStateMachines(editingObj).items
      .filter((_, i) => editing.mode === 'create' || i !== editing.index)
      .filter((sm): sm is StateMachine => !!sm);
    const dim = editing.dimension.trim();
    if (dim && others.some((sm) => String(sm.dimension || '').trim() === dim)) {
      problems.push(t('k_1c53b16d73', { p0: dim }));
    }
    const taken = others.flatMap((sm) => smPropNames(sm));
    const clash = draftProps.filter((p) => taken.includes(p));
    if (clash.length) problems.push(t('k_2b06a327fe', { p0: clash.join('、') }));
    const seen = new Set<string>();
    for (const s of declaredStates) {
      if (seen.has(s)) problems.push(t('k_16e24eaf75', { p0: s }));
      seen.add(s);
    }
    if (!editing.transitions.length) problems.push(t('k_7cfb8fe2fb'));
    const bad = editing.transitions.filter((x) => !x.from.trim() || !x.to.trim()
      || (stateOptions.length > 0 && (!stateOptions.includes(x.from.trim()) || !stateOptions.includes(x.to.trim()))));
    if (bad.length) problems.push(t('k_c09359638b', { p0: bad.length }));
  }
  const valid = !!editing && problems.length === 0 && brokenRows.length === 0;

  const submit = () => {
    if (readonly || !editing || !valid) return;
    const res = applyEdit(jsonContent, (d) => {
      const obj = rawObject(d, editing.objectKey);
      if (!obj) return 'not_found';
      const { items } = readStateMachines(obj);
      if (items.some((x) => x === null)) return false;   // 结构非法项：顶部已报错，不发未变更的保存（按钮已 disable，双保险）
      const base: any = editing.mode === 'edit' && items[editing.index] ? { ...items[editing.index] } : {};
      const dim = editing.dimension.trim();
      if (dim) base.dimension = dim; else delete base.dimension;
      if (editing.composite) {
        delete base.property;
        base.properties = [...editing.properties];
        base.derivation = editing.derivation.trim();
      } else {
        delete base.properties; delete base.derivation;
        base.property = editing.property;
      }
      const sts = editing.states.filter((s) => s.name.trim()).map((s) => ({
        name: s.name.trim(),
        ...(s.meaning.trim() ? { meaning: s.meaning.trim() } : {}),
        ...(s.is_initial ? { is_initial: true } : {}),
      }));
      if (sts.length) base.states = sts; else delete base.states;
      base.transitions = editing.transitions.map((x) => ({
        ...(x.key ? { key: x.key } : {}),
        from: x.from.trim(), to: x.to.trim(),
        ...(x.trigger.trim() ? { trigger: x.trigger.trim() } : {}),
        ...(x.condition.trim() ? { condition: x.condition.trim() } : {}),
        ...(x.reversible ? {} : { reversible: false }),
        ...(x.by_action ? { by_action: x.by_action } : {}),
      }));
      const list = items.slice();
      if (editing.mode === 'edit') list[editing.index] = base; else list.push(base);
      obj.state_machines = list;
      // 存量单数简写并入规范形态：二者并存会被服务端判 error（两份口径）
      delete obj.state_machine;
    }, onSave);
    if (res === 'not_found') { toast.error(t('k_15c42ad8e5', { p0: editing.objectKey })); return; }
    setEditing(null);
  };

  const remove = (objKey: string, index: number) => {
    if (readonly) return;
    if (!window.confirm(t('k_7565f9daa5'))) return;
    const res = applyEdit(jsonContent, (d) => {
      const obj = rawObject(d, objKey);
      if (!obj) return 'not_found';
      const { items } = readStateMachines(obj);
      if (items.some((x) => x === null)) return false;   // 结构非法项：顶部已报错，不发未变更的保存
      const list = items.filter((_, i) => i !== index);
      if (list.length) obj.state_machines = list; else delete obj.state_machines;
      delete obj.state_machine;
    }, onSave);
    if (res === 'not_found') toast.error(t('k_15c42ad8e5', { p0: objKey }));
    else if (res === false) toast.error(t('k_167894481e'));   // 结构非法：删了会连带丢掉非法项原值，宁可显式拒绝
  };

  const toDraft = (o: NonNullable<M234Doc['objects']>[number], sm: StateMachine | null, index: number, mode: 'create' | 'edit') => {
    const props = smPropNames(sm);
    const composite = props.length > 1;
    setEditing({
      mode, objectKey: o.key || '', index,
      dimension: String(sm?.dimension || ''),
      composite,
      property: composite ? '' : (props[0] || ''),
      properties: composite ? props : [],
      derivation: String(sm?.derivation || ''),
      states: (sm?.states || []).map((s) => ({
        name: String(s?.name || ''), meaning: String(s?.meaning || ''), is_initial: s?.is_initial === true,
      })),
      transitions: (sm?.transitions || []).map((x) => ({
        key: x.key, from: x.from || '', to: x.to || '', trigger: x.trigger || '',
        condition: x.condition || '', reversible: x.reversible !== false, by_action: x.by_action || '',
      })),
    });
  };
  const openEdit = (o: NonNullable<M234Doc['objects']>[number], sm: StateMachine | null, index: number) =>
    toDraft(o, sm, index, 'edit');

  return (
    <ScrollArea className="h-full">
      <div className="p-4">
        <TabToolbar title={t('k_1fb4fcf44e')} count={rows.length} unit={t('k_88aba50521')}
          createLabel={t('k_d272f8622d')}
          onCreate={readonly ? undefined : () => {
            const o = objects[0];
            toDraft(o || { key: '' }, null, readStateMachines(o).items.length, 'create');
          }} />
        <ObjectIssuesBanner issues={issues} />
        {brokenRows.length > 0 && (
          <div className="mb-3 flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-2 text-xs text-destructive">
            <AlertTriangle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
            <span>{t('k_21e93b2798', { p0: brokenRows.map((r) => `${r.o.key}#${r.index + 1}`).join('、') })}</span>
          </div>
        )}
        {rows.length === 0 && <M234Empty hint={t('k_33cafcca14')} />}
        <div className="space-y-3">
          {rows.map(({ o, sm, index, hasLegacy }) => {
            if (!sm) return null;   // 已在上方报错条里显式暴露，不静默丢
            const props = smPropNames(sm);
            const composite = smIsComposite(sm);
            return (
              <div key={`${o.key}#${index}`} className="border rounded-lg p-3">
                <div className="flex items-center gap-2 mb-1.5 flex-wrap">
                  <span className="text-sm font-medium">{o.display_name || o.key}</span>
                  <span className="text-xs text-muted-foreground">{o.key}</span>
                  {sm.dimension && <Badge className="text-[10px]">{sm.dimension}</Badge>}
                  <Badge variant="outline" className="text-[10px]">{props.join(' + ') || '—'}</Badge>
                  {composite && <Badge variant="secondary" className="text-[10px]">{t('k_79367db854')}</Badge>}
                  {!readonly && (
                    <ItemOps onEdit={() => openEdit(o, sm, index)} onDelete={() => remove(o.key || '', index)} />
                  )}
                </div>
                {hasLegacy && (
                  <p className="text-[10px] text-amber-600 mb-1.5">{t('k_69d99e95a4')}</p>
                )}
                {composite && sm.derivation && (
                  <p className="text-[11px] text-muted-foreground mb-1.5">{t('k_20c833d282')}：{sm.derivation}</p>
                )}
                {(sm.states || []).length > 0 && (
                  <div className="mb-1.5 flex flex-wrap gap-1">
                    {(sm.states || []).map((s, i) => (
                      <span key={`${s.name || ''}-${i}`} className="rounded bg-muted px-1.5 py-0.5 text-[10px]">
                        {s.name}
                        {s.is_initial ? `（${t('k_576c4cd7f7')}）` : ''}
                        {s.meaning ? `：${s.meaning}` : ''}
                      </span>
                    ))}
                  </div>
                )}
                <div className="space-y-1">
                  {(sm.transitions || []).map((tr, i) => (
                    <div key={tr.key || i} className="text-xs">
                      <span className="font-medium">{tr.from} → {tr.to}</span>
                      {tr.reversible === false && (
                        <span className="text-muted-foreground"> · {t('k_16954c95c6')}：{t('k_8bf5c10ad9')}</span>
                      )}
                      {tr.trigger && (
                        <span className="text-muted-foreground"> · {t('k_f5c9506c34')}：{tr.trigger}</span>
                      )}
                      {tr.condition && (
                        <span className="text-muted-foreground"> · {t('k_cf1747c9f0')}：{tr.condition}</span>
                      )}
                      {tr.by_action && (
                        <span className="text-muted-foreground"> · {t('k_775c282764')}：{actLabel(tr.by_action)}</span>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      <Dialog open={!readonly && !!editing} onOpenChange={(v) => !v && setEditing(null)}>
        <DialogContent className="max-w-2xl max-h-[88vh] overflow-y-auto overflow-x-hidden">
          <DialogHeader>
            <DialogTitle>{editing?.mode === 'edit' ? t('k_256d00ab20') : t('k_d272f8622d')}</DialogTitle>
          </DialogHeader>
          {editing && (
            <div className="space-y-3">
              <Field label={t('k_36c16b14cf')}>
                <Select value={editing.objectKey} disabled={editing.mode === 'edit'}
                  onValueChange={(v) => {
                    // 换对象 = 换值域：属性/状态/迁移全部重置，避免把上一对象的状态名带过来（服务端会判悬空）
                    const next = objects.find((o) => o.key === v);
                    setEditing({
                      ...editing, objectKey: v, index: readStateMachines(next).items.length,
                      composite: false, property: '', properties: [], derivation: '',
                      states: [], transitions: [],
                    });
                  }}>
                  <SelectTrigger><SelectValue placeholder={t('k_0d14cc5e65')} /></SelectTrigger>
                  <SelectContent>
                    {objects.map((o) => (
                      <SelectItem key={o.key} value={o.key || ''}>
                        {o.display_name || o.key}（{o.key}）
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field label={t('k_e50c55302b')}>
                <Input value={editing.dimension} placeholder={t('k_287a0d3699')}
                  onChange={(e) => setEditing({ ...editing, dimension: e.target.value })} />
              </Field>
              <div className="flex items-center gap-2">
                <Switch checked={editing.composite} onCheckedChange={(v) => setEditing({
                  ...editing, composite: v,
                  property: v ? '' : (editing.properties[0] || ''),
                  properties: v ? editing.properties : [],
                  derivation: v ? editing.derivation : '',
                })} />
                <Label className="text-xs">{t('k_cec8d86308')}</Label>
              </div>
              <Field label={t('k_e0d5734d15')}>
                {editing.composite ? (
                  propOptions.length ? (
                    <div className="max-h-36 overflow-y-auto overflow-x-hidden border rounded-md p-2 space-y-0.5">
                      {propOptions.map((n) => (
                        <label key={n} className="flex items-center gap-2 text-xs cursor-pointer min-w-0 py-0.5">
                          <input type="checkbox" className="shrink-0" checked={editing.properties.includes(n)}
                            onChange={(e) => setEditing({
                              ...editing,
                              properties: e.target.checked
                                ? [...editing.properties, n]
                                : editing.properties.filter((x) => x !== n),
                            })} />
                          <span className="flex-1 min-w-0 truncate" title={n}>{n}</span>
                        </label>
                      ))}
                    </div>
                  ) : (
                    <div className="text-xs text-muted-foreground">{t('k_14f9e0c8cf')}</div>
                  )
                ) : propOptions.length ? (
                  <Select value={editing.property || undefined}
                    onValueChange={(v) => setEditing({ ...editing, property: v })}>
                    <SelectTrigger><SelectValue placeholder={t('k_a951307a8d')} /></SelectTrigger>
                    <SelectContent>
                      {propOptions.map((n) => <SelectItem key={n} value={n}>{n}</SelectItem>)}
                    </SelectContent>
                  </Select>
                ) : (
                  <div className="text-xs text-muted-foreground">{t('k_14f9e0c8cf')}</div>
                )}
                {!editing.composite && editing.property && !stateOptions.length && (
                  <p className="text-[10px] text-amber-600">{t('k_10d883f632')}</p>
                )}
                {editing.composite && !declaredStates.length && (
                  <p className="text-[10px] text-amber-600">{t('k_d10ed5f2bc')}</p>
                )}
              </Field>
              {editing.composite && (
                <Field label={t('k_20c833d282')}>
                  <Textarea rows={2} value={editing.derivation} placeholder={t('k_fef34efd8e')}
                    onChange={(e) => setEditing({ ...editing, derivation: e.target.value })} />
                </Field>
              )}
              <FormSection title={t('k_025aa44bfb')} hint={t('k_6f166c8163')}>
                {editing.states.map((s, i) => (
                  <div key={i} className="flex items-end gap-2">
                    <div className="flex-1 min-w-0">
                      <Field label={t('k_6ff86c8d96')}>
                        <Input value={s.name} onChange={(e) => {
                          const next = [...editing.states]; next[i] = { ...s, name: e.target.value };
                          setEditing({ ...editing, states: next });
                        }} />
                      </Field>
                    </div>
                    <div className="flex-1 min-w-0">
                      <Field label={t('k_104d11e42e')}>
                        <Input value={s.meaning} onChange={(e) => {
                          const next = [...editing.states]; next[i] = { ...s, meaning: e.target.value };
                          setEditing({ ...editing, states: next });
                        }} />
                      </Field>
                    </div>
                    <div className="flex items-center gap-2 pb-1 shrink-0">
                      <Label className="text-xs">{t('k_576c4cd7f7')}</Label>
                      <Switch checked={s.is_initial} onCheckedChange={(v) => {
                        const next = [...editing.states]; next[i] = { ...s, is_initial: v };
                        setEditing({ ...editing, states: next });
                      }} />
                    </div>
                    <Button variant="outline" size="sm" className="mb-0.5 shrink-0"
                      onClick={() => setEditing({
                        ...editing, states: editing.states.filter((_, j) => j !== i),
                      })}>{t('k_3755f56f2f')}</Button>
                  </div>
                ))}
                <Button variant="outline" size="sm" onClick={() => setEditing({
                  ...editing, states: [...editing.states, { name: '', meaning: '', is_initial: false }],
                })}>{t('k_8221c32ace')}</Button>
              </FormSection>
              <FormSection title={t('k_831dfad4be')} hint={t('k_1fb4fcf44e')}>
                {editing.transitions.map((tr, i) => (
                  <div key={i} className="border rounded-md p-2 space-y-2">
                    <div className="grid grid-cols-2 gap-2">
                      <Field label={t('k_e4ff26de01')}>
                        {stateOptions.length ? (
                          <Select value={tr.from || undefined}
                            onValueChange={(v) => {
                              const next = [...editing.transitions]; next[i] = { ...tr, from: v };
                              setEditing({ ...editing, transitions: next });
                            }}>
                            <SelectTrigger><SelectValue placeholder={t('k_e4ff26de01')} /></SelectTrigger>
                            <SelectContent>
                              {stateOptions.map((s) => <SelectItem key={s} value={s}>{s}</SelectItem>)}
                            </SelectContent>
                          </Select>
                        ) : (
                          <Input value={tr.from} onChange={(e) => {
                            const next = [...editing.transitions]; next[i] = { ...tr, from: e.target.value };
                            setEditing({ ...editing, transitions: next });
                          }} />
                        )}
                      </Field>
                      <Field label={t('k_5f1f54f9d4')}>
                        {stateOptions.length ? (
                          <Select value={tr.to || undefined}
                            onValueChange={(v) => {
                              const next = [...editing.transitions]; next[i] = { ...tr, to: v };
                              setEditing({ ...editing, transitions: next });
                            }}>
                            <SelectTrigger><SelectValue placeholder={t('k_5f1f54f9d4')} /></SelectTrigger>
                            <SelectContent>
                              {stateOptions.map((s) => <SelectItem key={s} value={s}>{s}</SelectItem>)}
                            </SelectContent>
                          </Select>
                        ) : (
                          <Input value={tr.to} onChange={(e) => {
                            const next = [...editing.transitions]; next[i] = { ...tr, to: e.target.value };
                            setEditing({ ...editing, transitions: next });
                          }} />
                        )}
                      </Field>
                    </div>
                    <div className="grid grid-cols-2 gap-2">
                      <Field label={t('k_f5c9506c34')}>
                        <Input value={tr.trigger} onChange={(e) => {
                          const next = [...editing.transitions]; next[i] = { ...tr, trigger: e.target.value };
                          setEditing({ ...editing, transitions: next });
                        }} />
                      </Field>
                      <Field label={t('k_cf1747c9f0')}>
                        <Input value={tr.condition} onChange={(e) => {
                          const next = [...editing.transitions]; next[i] = { ...tr, condition: e.target.value };
                          setEditing({ ...editing, transitions: next });
                        }} />
                      </Field>
                    </div>
                    <div className="flex items-end gap-2">
                      <div className="flex-1">
                        <Field label={t('k_775c282764')}>
                          <Select value={tr.by_action || '__none__'}
                            onValueChange={(v) => {
                              const next = [...editing.transitions];
                              next[i] = { ...tr, by_action: v === '__none__' ? '' : v };
                              setEditing({ ...editing, transitions: next });
                            }}>
                            <SelectTrigger><SelectValue /></SelectTrigger>
                            <SelectContent>
                              <SelectItem value="__none__">{t('k_bf7d1db774')}</SelectItem>
                              {actOptions.map((a) => <SelectItem key={a.value} value={a.value}>{a.label}</SelectItem>)}
                            </SelectContent>
                          </Select>
                          {!actOptions.length && (
                            <p className="text-[10px] text-muted-foreground">{t('k_4803098b5a')}</p>
                          )}
                        </Field>
                      </div>
                      <div className="flex items-center gap-2 pb-1">
                        <Label className="text-xs">{t('k_16954c95c6')}</Label>
                        <Switch checked={tr.reversible} onCheckedChange={(v) => {
                          const next = [...editing.transitions]; next[i] = { ...tr, reversible: v };
                          setEditing({ ...editing, transitions: next });
                        }} />
                      </div>
                      <Button variant="outline" size="sm" className="mb-0.5"
                        onClick={() => setEditing({
                          ...editing, transitions: editing.transitions.filter((_, j) => j !== i),
                        })}>{t('k_3755f56f2f')}</Button>
                    </div>
                  </div>
                ))}
                <Button variant="outline" size="sm" onClick={() => setEditing({
                  ...editing,
                  transitions: [...editing.transitions,
                    { from: '', to: '', trigger: '', condition: '', reversible: true, by_action: '' }],
                })}>{t('k_fc0bd70e03')}</Button>
              </FormSection>
              {problems.length > 0 && (
                <div className="rounded-md border border-destructive/40 bg-destructive/5 p-2">
                  <div className="flex items-start gap-2 text-xs text-destructive">
                    <AlertTriangle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
                    <div className="space-y-0.5 min-w-0">
                      <div>{t('k_03054d592e')}</div>
                      {problems.map((p, i) => <div key={i}>· {p}</div>)}
                    </div>
                  </div>
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditing(null)}>{t('k_4d0b4688c7')}</Button>
            <Button onClick={submit} disabled={!valid}>{t('k_fadf24dbc5')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </ScrollArea>
  );
}

/** 一条长尾边界（`objects[].edge_cases[]`）：编辑器只写这五个键，其余键原样回写（不静默抹）。 */
const EDGE_CASE_KNOWN_KEYS = ['name', 'situation', 'handling', 'related_states', 'related_rules'] as const;

/**
 * 编辑态的一行长尾边界。
 * - 读成 `null`：原值不是对象（服务端判 error）——只允许在 JSON 里修，保存整体禁用，原值不静默丢；
 * - `statesRaw` / `rulesRaw`：原 `related_states` / `related_rules` 不是数组（服务端按字符迭代判一堆悬空），
 *   保留原值用于显式报错，用户一旦勾选/取消即转成数组；
 * - `extra`：编辑器不管理的键，原样保留并在卡片上显式告知。
 */
type EdgeCaseRow = {
  name: string;
  situation: string;
  handling: string;
  related_states: string[];
  related_rules: string[];
  statesRaw?: any;
  rulesRaw?: any;
  extra: Record<string, any>;
};

/** 读对象的长尾边界为编辑行；结构非法项保留为 null（fail-loud，不静默丢）。 */
function readEdgeCases(o: any): { items: (EdgeCaseRow | null)[]; invalidShape: boolean } {
  const raw = o?.edge_cases;
  if (raw === undefined || raw === null) return { items: [], invalidShape: false };
  if (!Array.isArray(raw)) return { items: [], invalidShape: true };
  const items = raw.map((ec: any): EdgeCaseRow | null => {
    if (!ec || typeof ec !== 'object' || Array.isArray(ec)) return null;
    const extra: Record<string, any> = {};
    for (const [k, v] of Object.entries(ec)) {
      if (!(EDGE_CASE_KNOWN_KEYS as readonly string[]).includes(k)) extra[k] = v;
    }
    const rs = ec.related_states;
    const rr = ec.related_rules;
    const rsIsArray = Array.isArray(rs);
    const rrIsArray = Array.isArray(rr);
    return {
      name: String(ec.name ?? ''),
      situation: String(ec.situation ?? ''),
      handling: String(ec.handling ?? ''),
      related_states: rsIsArray ? rs.map((x: any) => String(x ?? '')) : [],
      related_rules: rrIsArray ? rr.map((x: any) => String(x ?? '')) : [],
      ...(rs === undefined || rs === null || rsIsArray ? {} : { statesRaw: rs }),
      ...(rr === undefined || rr === null || rrIsArray ? {} : { rulesRaw: rr }),
      extra,
    };
  });
  return { items, invalidShape: false };
}

/** 编辑行 → 落库形态（未知键与非数组原值原样回写，删除其它条目时也不改动它们）。 */
function edgeCasePayload(r: EdgeCaseRow): any {
  return {
    name: r.name,
    situation: r.situation,
    handling: r.handling,
    ...(r.statesRaw !== undefined ? { related_states: r.statesRaw }
      : (r.related_states.length ? { related_states: [...r.related_states] } : {})),
    ...(r.rulesRaw !== undefined ? { related_rules: r.rulesRaw }
      : (r.related_rules.length ? { related_rules: [...r.related_rules] } : {})),
    ...r.extra,
  };
}

/** related_states 的合法值域（与后端 `_sm_state_names` 同口径：显式 states[].name ∪ transitions 的 from/to）。 */
function edgeCaseStateNames(o: any): string[] {
  const names: string[] = [];
  const push = (v: any) => {
    const n = String(v || '').trim();
    if (n && !names.includes(n)) names.push(n);
  };
  for (const sm of readStateMachines(o).items) {
    if (!sm) continue;
    for (const s of (sm.states || [])) push(s?.name);
    for (const tr of (sm.transitions || [])) { push(tr?.from); push(tr?.to); }
  }
  return names;
}

/**
 * 对象级长尾边界页签（`objects[].edge_cases[]`）：异常/罕见情况下业务怎么处理。
 * 没有它，模型遇到例外只能自行推测处置口径（见 rag/edge_case.py 与 knowledge_search 的 edge_cases[]）。
 * 落库走 save_draft 级联；本地校验与后端 `validate_edge_cases` 同口径（服务端仍会再校一遍）。
 */
export function ModelEdgeCasesTab({ jsonContent, onSave, readonly = false }: { jsonContent: string; onSave: (next: string) => void; readonly?: boolean }) {
  const { t } = useTranslation('ui');
  const { doc, issues } = parseM234(jsonContent);
  const [editing, setEditing] = useState<null | {
    mode: 'create' | 'edit'; objectKey: string; index: number;
    name: string; situation: string; handling: string;
    related_states: string[]; related_rules: string[];
    statesRaw?: any; rulesRaw?: any;
    extra: Record<string, any>;
  }>(null);

  if (!doc) return <M234Empty hint={t('k_0814573a76')} />;
  const objects = doc.objects || [];
  const ruleKeys = (doc.rules || []).map((r) => String(r.key || '').trim()).filter(Boolean);
  /** 展平到「一个对象的一条长尾边界」粒度；结构非法项保留为 null（fail-loud，不静默丢） */
  const rows = objects.flatMap((o) => {
    const { items } = readEdgeCases(o);
    const stateNames = edgeCaseStateNames(o);
    return items.map((ec, index) => ({ o, ec, index, stateNames }));
  });
  const brokenRows = rows.filter((r) => r.ec === null);
  const invalidShapeObjects = objects.filter((o) => readEdgeCases(o).invalidShape);
  /** 结构非法清单：顶部报错条与弹窗禁存原因共用同一份（保存被禁用时必须看得到原因） */
  const brokenLabels = [
    ...invalidShapeObjects.map((o) => o.key || '?'),
    ...brokenRows.map((r) => `${r.o.key || '?'}#${r.index + 1}`),
  ];

  const editingObj = editing ? objects.find((o) => o.key === editing.objectKey) : undefined;
  const validStates = edgeCaseStateNames(editingObj);
  const danglingStates = (editing?.related_states || []).filter((s) => s.trim() && !validStates.includes(s.trim()));
  const danglingRules = (editing?.related_rules || []).filter((r) => r.trim() && !ruleKeys.includes(r.trim()));
  // 悬空项也进选项：否则用户无法取消勾选，只能干看着保存按钮禁用
  const stateOptions = [...new Set([...validStates, ...danglingStates])].map((v) => ({ value: v, label: v }));
  const ruleOptions = [...new Set([...ruleKeys, ...danglingRules])].map((v) => ({
    value: v,
    label: String((doc.rules || []).find((r) => String(r.key || '').trim() === v)?.statement || v),
  }));

  // —— 与 validate_edge_cases 同口径的本地校验（服务端仍会再校一遍）——
  const problems: string[] = [];
  if (editing) {
    if (!editing.objectKey) problems.push(t('k_0d14cc5e65'));
    const nm = editing.name.trim();
    if (!nm) problems.push(t('k_df09fff77b'));
    else {
      const others = readEdgeCases(editingObj).items
        .filter((_, i) => editing.mode === 'create' || i !== editing.index)
        .filter((x): x is EdgeCaseRow => !!x);
      if (others.some((x) => x.name.trim() === nm)) problems.push(t('k_b9c825ea3e', { p0: nm }));
    }
    if (!editing.situation.trim()) problems.push(t('k_b456441725'));
    if (!editing.handling.trim()) problems.push(t('k_3bb5484595'));
    if (editing.statesRaw !== undefined) problems.push(t('k_8626c932e2', { p0: 'related_states' }));
    if (editing.rulesRaw !== undefined) problems.push(t('k_8626c932e2', { p0: 'related_rules' }));
    if (danglingStates.length) problems.push(t('k_258567366e', { p0: danglingStates.join('、') }));
    if (danglingRules.length) problems.push(t('k_258567366e', { p0: danglingRules.join('、') }));
    if (brokenLabels.length) problems.push(t('k_8626c932e2', { p0: brokenLabels.join('、') }));
  }
  const valid = !!editing && problems.length === 0;

  const submit = () => {
    if (readonly || !editing || !valid) return;
    const res = applyEdit(jsonContent, (d) => {
      const obj = rawObject(d, editing.objectKey);
      if (!obj) return 'not_found';
      const { items, invalidShape } = readEdgeCases(obj);
      if (invalidShape || items.some((x) => x === null)) return false;   // 有结构非法项：拒绝保存（按钮已 disable，双保险）
      const row: EdgeCaseRow = {
        name: editing.name.trim(),
        situation: editing.situation.trim(),
        handling: editing.handling.trim(),
        related_states: editing.related_states.map((s) => s.trim()).filter(Boolean),
        related_rules: editing.related_rules.map((r) => r.trim()).filter(Boolean),
        ...(editing.statesRaw !== undefined ? { statesRaw: editing.statesRaw } : {}),
        ...(editing.rulesRaw !== undefined ? { rulesRaw: editing.rulesRaw } : {}),
        extra: editing.extra,
      };
      const list = items.slice();
      if (editing.mode === 'edit') list[editing.index] = row; else list.push(row);
      const payloads = list.map((x) => edgeCasePayload(x as EdgeCaseRow));
      if (payloads.length) obj.edge_cases = payloads; else delete obj.edge_cases;
    }, onSave);
    if (res === 'not_found') { toast.error(t('k_15c42ad8e5', { p0: editing.objectKey })); return; }
    setEditing(null);
  };

  const remove = (objKey: string, index: number) => {
    if (readonly) return;
    const obj = objects.find((o) => o.key === objKey);
    const row = obj ? readEdgeCases(obj).items[index] : null;
    if (!window.confirm(t('k_5b440bc411', { p0: row?.name || `#${index + 1}` }))) return;
    const res = applyEdit(jsonContent, (d) => {
      const target = rawObject(d, objKey);
      if (!target) return 'not_found';
      const { items, invalidShape } = readEdgeCases(target);
      if (invalidShape || items.some((x) => x === null)) return false;
      const list = items.filter((_, i) => i !== index).map((x) => edgeCasePayload(x as EdgeCaseRow));
      if (list.length) target.edge_cases = list; else delete target.edge_cases;
    }, onSave);
    if (res === 'not_found') toast.error(t('k_15c42ad8e5', { p0: objKey }));
    else if (res === false) toast.error(t('k_167894481e'));   // 结构非法：删了会连带丢掉非法项原值，宁可显式拒绝
  };

  const toDraft = (o: any, ec: EdgeCaseRow | null, index: number, mode: 'create' | 'edit') => {
    setEditing({
      mode, objectKey: o?.key || '', index,
      name: ec?.name || '', situation: ec?.situation || '', handling: ec?.handling || '',
      related_states: ec ? [...ec.related_states] : [],
      related_rules: ec ? [...ec.related_rules] : [],
      ...(ec?.statesRaw !== undefined ? { statesRaw: ec.statesRaw } : {}),
      ...(ec?.rulesRaw !== undefined ? { rulesRaw: ec.rulesRaw } : {}),
      extra: ec ? { ...ec.extra } : {},
    });
  };

  return (
    <ScrollArea className="h-full">
      <div className="p-4">
        <TabToolbar title={t('k_9ec8dcadf3')} count={rows.length} unit={t('k_71f7202c3d')}
          createLabel={t('k_8d57d1ca00')}
          onCreate={readonly ? undefined : () => {
            const o = objects[0];
            toDraft(o || { key: '' }, null, o ? readEdgeCases(o).items.length : 0, 'create');
          }} />
        <ObjectIssuesBanner issues={issues} />
        {(brokenLabels.length > 0) && (
          <div className="mb-3 flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-2 text-xs text-destructive">
            <AlertTriangle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
            <span>{t('k_8626c932e2', { p0: brokenLabels.join('、') })}</span>
          </div>
        )}
        {rows.length === 0 && <M234Empty hint={t('k_cab2f6ac41')} />}
        <div className="space-y-2">
          {rows.map(({ o, ec, index, stateNames }) => {
            if (!ec) return null;   // 已在上方报错条里显式暴露，不静默丢
            const dangling = [
              ...ec.related_states.filter((s) => s.trim() && !stateNames.includes(s.trim())),
              ...ec.related_rules.filter((r) => r.trim() && !ruleKeys.includes(r.trim())),
            ];
            const rawFields = [ec.statesRaw !== undefined ? 'related_states' : '', ec.rulesRaw !== undefined ? 'related_rules' : ''].filter(Boolean);
            return (
              <div key={`${o.key}#${index}`} className="border rounded-lg p-3">
                <div className="flex items-center gap-2 mb-1.5 flex-wrap">
                  <span className="text-sm font-medium">{ec.name || t('k_df09fff77b')}</span>
                  <Badge variant="outline" className="text-[10px]">{o.display_name || o.key}</Badge>
                  <span className="text-xs text-muted-foreground">{o.key}</span>
                  {!readonly && (
                    <ItemOps onEdit={() => toDraft(o, ec, index, 'edit')} onDelete={() => remove(o.key || '', index)} />
                  )}
                </div>
                <div className="text-xs text-muted-foreground">{t('k_c47e474a5f')}：{ec.situation || '—'}</div>
                <div className="text-xs text-muted-foreground mt-0.5">{t('k_48f69d313d')}：{ec.handling || '—'}</div>
                {ec.related_states.length > 0 && (
                  <div className="text-xs text-muted-foreground mt-0.5">{t('k_7fe8c123ff')}：{ec.related_states.join('、')}</div>
                )}
                {ec.related_rules.length > 0 && (
                  <div className="text-xs text-muted-foreground mt-0.5">{t('k_5f6aa9e406')}：{ec.related_rules.join('、')}</div>
                )}
                {(dangling.length > 0 || rawFields.length > 0) && (
                  <div className="mt-1 flex items-start gap-1 text-[11px] text-destructive">
                    <AlertTriangle className="h-3 w-3 mt-0.5 shrink-0" />
                    <span>
                      {dangling.length > 0 && t('k_258567366e', { p0: dangling.join('、') })}
                      {rawFields.length > 0 && t('k_8626c932e2', { p0: rawFields.join('、') })}
                    </span>
                  </div>
                )}
                {Object.keys(ec.extra).length > 0 && (
                  <div className="mt-1 text-[10px] text-muted-foreground">{t('k_c18f66be4d', { p0: Object.keys(ec.extra).join('、') })}</div>
                )}
              </div>
            );
          })}
        </div>
      </div>

      <Dialog open={!readonly && !!editing} onOpenChange={(v) => !v && setEditing(null)}>
        <DialogContent className="max-w-2xl max-h-[88vh] overflow-y-auto overflow-x-hidden">
          <DialogHeader>
            <DialogTitle>{editing?.mode === 'edit' ? t('k_1fc7f555aa') : t('k_8d57d1ca00')}</DialogTitle>
          </DialogHeader>
          {editing && (
            <div className="space-y-3">
              <Field label={t('k_36c16b14cf')}>
                <Select value={editing.objectKey} disabled={editing.mode === 'edit'}
                  onValueChange={(v) => {
                    // 换对象 = 换值域：相关状态必须重置，否则会把上一对象的状态名带过来（服务端判悬空）
                    const next = objects.find((o) => o.key === v);
                    setEditing({
                      ...editing, objectKey: v, index: readEdgeCases(next).items.length,
                      related_states: [], statesRaw: undefined,
                    });
                  }}>
                  <SelectTrigger><SelectValue placeholder={t('k_0d14cc5e65')} /></SelectTrigger>
                  <SelectContent>
                    {objects.map((o) => (
                      <SelectItem key={o.key} value={o.key || ''}>
                        {o.display_name || o.key}（{o.key}）
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field label={t('k_1be7ae4fc2')}>
                <Input value={editing.name} onChange={(e) => setEditing({ ...editing, name: e.target.value })} />
              </Field>
              <Field label={t('k_c47e474a5f')}>
                <Textarea rows={2} value={editing.situation}
                  onChange={(e) => setEditing({ ...editing, situation: e.target.value })} />
              </Field>
              <Field label={t('k_48f69d313d')}>
                <Textarea rows={2} value={editing.handling}
                  onChange={(e) => setEditing({ ...editing, handling: e.target.value })} />
              </Field>
              <Field label={t('k_7fe8c123ff')}>
                <CheckList options={stateOptions} value={editing.related_states} empty={t('k_743342e7cb')}
                  onChange={(v) => setEditing({ ...editing, related_states: v, statesRaw: undefined })} />
              </Field>
              <Field label={t('k_5f6aa9e406')}>
                <CheckList options={ruleOptions} value={editing.related_rules} empty={t('k_95718bb1db')}
                  onChange={(v) => setEditing({ ...editing, related_rules: v, rulesRaw: undefined })} />
              </Field>
              {problems.length > 0 && (
                <div className="rounded-md border border-destructive/40 bg-destructive/5 p-2 text-xs text-destructive space-y-1">
                  {problems.map((p, i) => <div key={i}>{p}</div>)}
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditing(null)}>{t('k_4d0b4688c7')}</Button>
            <Button onClick={submit} disabled={!valid}>{t('k_fadf24dbc5')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </ScrollArea>
  );
}

/** M3 规则页签：口径/约束/质量/权限规则（支持新建/编辑/删除）。 */
export function ModelRulesTab({ jsonContent, onSave, readonly = false }: { jsonContent: string; onSave: (next: string) => void; readonly?: boolean }) {
  const { t } = useTranslation('ui');
  const { doc, issues } = parseM234(jsonContent);
  const [editing, setEditing] = useState<null | {
    mode: 'create' | 'edit'; origKey?: string; key: string; type: string;
    statement: string; source: string;
    subject: string; action: string; level: string; applies_to: string[];
  }>(null);

  if (!doc) return <M234Empty hint={t('k_0814573a76')} />;
  const rules = doc.rules || [];
  const objOptions = (doc.objects || []).map((o) => ({ value: o.key || '', label: o.display_name || o.key || '' }));

  const submit = () => {
    if (!editing || !editing.key.trim()) return;
    applyEdit(jsonContent, (d) => {
      d.rules = d.rules || [];
      const enforcement = editing.type === 'permission'
        ? { subject: editing.subject.trim(), action: editing.action.trim() || '*', level: editing.level }
        : { applies_to: editing.applies_to };
      const payload = {
        key: editing.key.trim(), type: editing.type,
        statement: editing.statement.trim(), source: editing.source.trim(), enforcement,
      };
      if (editing.mode === 'edit' && editing.origKey) {
        const idx = d.rules.findIndex((r: any) => r.key === editing.origKey);
        if (idx >= 0) d.rules[idx] = { ...d.rules[idx], ...payload };
        else d.rules.push(payload);
      } else {
        d.rules.push(payload);
      }
    }, onSave);
    setEditing(null);
  };

  const remove = (rkey: string) => {
    if (readonly) return;
    if (!window.confirm(t('k_a00da004f0', { p0: rkey }))) return;
    applyEdit(jsonContent, (d) => {
      d.rules = (d.rules || []).filter((r: any) => r.key !== rkey);
    }, onSave);
  };

  return (
    <ScrollArea className="h-full">
      <div className="p-4">
        <TabToolbar title={t("k_9f21293dc9")} count={rules.length} unit={t('k_ecb4f20944')}
          createLabel={t('k_f10ed4681f')}
          onCreate={readonly ? undefined : () => setEditing({
            mode: 'create', key: '', type: 'business_constraint', statement: '', source: '',
            subject: 'role:admin', action: '*', level: 'allow', applies_to: [],
          })} />
        <ObjectIssuesBanner issues={issues} />
        {rules.length === 0 && <M234Empty hint={t('k_9d43a19751')} />}
        <div className="space-y-2">
          {rules.map((r) => (
            <div key={r.key} className="border rounded-lg p-3">
              <div className="flex items-center gap-2">
                <Badge variant="secondary">{ruleBadge(r.type)}</Badge>
                {r.enforcement?.level && <Badge variant="outline">{r.enforcement.level}</Badge>}
                <span className="text-xs text-muted-foreground">{r.key}</span>
                {!readonly && (
                  <ItemOps
                    onEdit={() => setEditing({
                      mode: 'edit', origKey: r.key, key: r.key || '', type: r.type || 'business_constraint',
                      statement: r.statement || '', source: r.source || '',
                      subject: r.enforcement?.subject || 'role:admin',
                      action: r.enforcement?.action || '*',
                      level: r.enforcement?.level || 'allow',
                      applies_to: r.enforcement?.applies_to || [],
                    })}
                    onDelete={() => remove(r.key || '')} />
                )}
              </div>
              <div className="text-sm mt-1.5">{r.statement || t('k_42957a482d')}</div>
              {r.enforcement?.subject && (
                <div className="text-xs text-muted-foreground mt-1">
                  {t('k_f2f1c917ed', { p0: r.enforcement.subject, p1: r.enforcement.action ? ` × ${r.enforcement.action}` : '' })}
                </div>
              )}
              {r.source && <div className="text-xs text-muted-foreground mt-0.5">{t('k_e97b6e0954', { p0: r.source })}</div>}
            </div>
          ))}
        </div>
      </div>

      <Dialog open={!readonly && !!editing} onOpenChange={(v) => !v && setEditing(null)}>
        <DialogContent className="max-w-md max-h-[88vh] overflow-y-auto overflow-x-hidden">
          <DialogHeader>
            <DialogTitle>{editing?.mode === 'edit' ? t('k_a1d940b0dc') : t('k_f10ed4681f')}</DialogTitle>
          </DialogHeader>
          {editing && (
            <div className="space-y-3">
              <Field label={t('k_54ffe94bb7')}>
                <Input value={editing.key} disabled={editing.mode === 'edit'}
                  onChange={(e) => setEditing({ ...editing, key: e.target.value })} />
              </Field>
              <Field label={t("k_7655f477f1")}>
                <Select value={editing.type} disabled={editing.mode === 'edit'}
                  onValueChange={(v) => setEditing({ ...editing, type: v })}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="business_constraint">{t("k_705ff04956")}</SelectItem>
                    <SelectItem value="metric_constraint">{t("k_3402b1c79a")}</SelectItem>
                    <SelectItem value="quality">{t("k_e974beee2d")}</SelectItem>
                    <SelectItem value="permission">{t("k_95f4519aab")}</SelectItem>
                  </SelectContent>
                </Select>
              </Field>
              <Field label={t("k_e2b75130ec")}>
                <Textarea rows={2} value={editing.statement} placeholder={t("k_8373a77eff")}
                  onChange={(e) => setEditing({ ...editing, statement: e.target.value })} />
              </Field>
              <Field label={t("k_b88fdb4275")}>
                <Input value={editing.source} placeholder={t('k_b50a4f70b8')}
                  onChange={(e) => setEditing({ ...editing, source: e.target.value })} />
              </Field>
              {editing.type === 'permission' ? (
                <>
                  <Field label={t('k_9871775e33')}>
                    <Input value={editing.subject} placeholder="role:admin"
                      onChange={(e) => setEditing({ ...editing, subject: e.target.value })} />
                  </Field>
                  <Field label={t('k_3db63f8c0e')}>
                    <Input value={editing.action} placeholder="*"
                      onChange={(e) => setEditing({ ...editing, action: e.target.value })} />
                  </Field>
                  <Field label={t("k_3682923533")}>
                    <Select value={editing.level}
                      onValueChange={(v) => setEditing({ ...editing, level: v })}>
                      <SelectTrigger><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value="allow">{t("k_f687b1634f")}</SelectItem>
                        <SelectItem value="require_approval">{t('k_5072107492')}</SelectItem>
                        <SelectItem value="deny">{t("k_d93d771421")}</SelectItem>
                      </SelectContent>
                    </Select>
                  </Field>
                </>
              ) : (
                <Field label={t("k_c763413aa1")}>
                  <CheckList options={objOptions} value={editing.applies_to} empty={t('k_4c2bfa7fb6')}
                    onChange={(v) => setEditing({ ...editing, applies_to: v })} />
                </Field>
              )}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditing(null)}>{t("k_4d0b4688c7")}</Button>
            <Button onClick={submit} disabled={!editing?.key.trim()}>{t("k_fadf24dbc5")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </ScrollArea>
  );
}

/** 任务流步骤（`scenarios[].flow[]`）：编辑器只写这六个键，其余键原样回写（不静默抹）。 */
const FLOW_KNOWN_KEYS = ['order', 'action', 'purpose', 'produces', 'consumes', 'gated_by'] as const;

/**
 * 编辑态的一行步骤。
 * - `broken`：原值不是对象（服务端判 error）——只允许删除，原值不静默丢；
 * - `gatedByRaw`：原 `gated_by` 不是数组（服务端会按字符迭代判一堆悬空），保留原值用于显式报错，
 *   用户一旦勾选/取消规则即转成数组；
 * - `extra`：编辑器不管理的键（`perm_code` / `channel` / `action_label` / `gated_by_principles`…），
 *   原样保留并在界面上显式告知（ontology-modeling §10.1：这三项由系统本体派生，业务本体不该手写）。
 */
type FlowRow = {
  rid: string;
  broken: boolean;
  raw?: any;
  action: string;
  purpose: string;
  produces: string;
  consumes: string;
  gated_by: string[];
  gatedByRaw?: any;
  extra: Record<string, any>;
};

let flowRidSeq = 0;
const nextFlowRid = () => `flow-${++flowRidSeq}`;

/** 读场景的 flow 为编辑行；结构非法项保留为 broken 行（fail-loud，不静默丢）。 */
function readFlowRows(s: any): { rows: FlowRow[]; invalidShape: boolean } {
  const raw = s?.flow;
  if (raw === undefined || raw === null) return { rows: [], invalidShape: false };
  if (!Array.isArray(raw)) return { rows: [], invalidShape: true };
  const rows: FlowRow[] = raw.map((st: any) => {
    if (!st || typeof st !== 'object' || Array.isArray(st)) {
      return {
        rid: nextFlowRid(), broken: true, raw: st, action: '', purpose: '',
        produces: '', consumes: '', gated_by: [], extra: {},
      };
    }
    const extra: Record<string, any> = {};
    for (const [k, v] of Object.entries(st)) {
      if (!(FLOW_KNOWN_KEYS as readonly string[]).includes(k)) extra[k] = v;
    }
    const gb = st.gated_by;
    const gbIsArray = Array.isArray(gb);
    return {
      rid: nextFlowRid(),
      broken: false,
      action: String(st.action ?? ''),
      purpose: String(st.purpose ?? ''),
      produces: String(st.produces ?? ''),
      consumes: String(st.consumes ?? ''),
      gated_by: gbIsArray ? gb.map((x: any) => String(x ?? '')) : [],
      ...(gb === undefined || gb === null || gbIsArray ? {} : { gatedByRaw: gb }),
      extra,
    };
  });
  return { rows, invalidShape: false };
}

/**
 * 编辑行 → 落库形态：步序一律按当前顺序重排 1..N（服务端要求连续不重复）；
 * 空数组服务端判 error，所以「没有步骤」= 不写 flow 键（问答型场景本来就不该写 flow）。
 */
function writeFlowRows(rows: FlowRow[]): any[] | undefined {
  if (!rows.length) return undefined;
  return rows.map((r, i) => ({
    order: i + 1,
    action: r.action.trim(),
    purpose: r.purpose.trim(),
    ...(r.produces.trim() ? { produces: r.produces.trim() } : {}),
    ...(r.consumes.trim() ? { consumes: r.consumes.trim() } : {}),
    ...(r.gated_by.length ? { gated_by: r.gated_by.map((x) => x.trim()).filter(Boolean) } : {}),
    ...r.extra,
  }));
}

/** 卡片只读展示用：拿到原始步骤数组（结构非法时 invalid=true，由调用方显式报错）。 */
function flowStepsOf(s: any): { steps: any[]; invalid: boolean } {
  const raw = s?.flow;
  if (raw === undefined || raw === null) return { steps: [], invalid: false };
  if (!Array.isArray(raw)) return { steps: [], invalid: true };
  return { steps: raw, invalid: false };
}

/** M4 场景页签：使用场景（支持新建/编辑/删除）+ 任务流 `flow[]` 编辑器。 */
export function ModelScenariosTab({ jsonContent, onSave, readonly = false }: { jsonContent: string; onSave: (next: string) => void; readonly?: boolean }) {
  const { t } = useTranslation('ui');
  const { doc, issues } = parseM234(jsonContent);
  const [editing, setEditing] = useState<null | {
    mode: 'create' | 'edit'; origKey?: string; key: string; title: string; goal: string;
    uses_objects: string[]; uses_actions: string[]; uses_rules: string[]; eval_seed: string;
    route_sources: string[]; join_hint: string;
    /** 任务流编辑行（结构非法项保留为 broken 行，不静默丢） */
    flowRows: FlowRow[];
    /** 原 flow 不是数组（服务端判 error）：显式报错，清空步骤保存即删除该键 */
    flowInvalidShape: boolean;
  }>(null);

  if (!doc) return <M234Empty hint={t('k_0814573a76')} />;
  const scenarios = doc.scenarios || [];
  const srcOptions = useSourceOntologies().map((s) => ({ value: s.name, label: s.name }));
  const objOptions = (doc.objects || []).map((o) => ({ value: o.key || '', label: o.display_name || o.key || '' }));
  const actOptions = (doc.objects || []).flatMap((o) => (o.actions || [])
    .map((a) => ({ value: a.key || '', label: `${a.label || a.key}（${o.key}）` })));
  const ruleOptions = (doc.rules || []).map((r) => ({ value: r.key || '', label: r.statement || r.key || '' }));
  const actLabel = (key?: string) => actOptions.find((x) => x.value === key)?.label || key || '';

  // —— 任务流编辑行操作 ——
  const patchRow = (i: number, patch: Partial<FlowRow>) => {
    if (!editing) return;
    const next = editing.flowRows.slice();
    next[i] = { ...next[i], ...patch };
    setEditing({ ...editing, flowRows: next });
  };
  const moveRow = (i: number, dir: -1 | 1) => {
    if (!editing) return;
    const j = i + dir;
    if (j < 0 || j >= editing.flowRows.length) return;
    const next = editing.flowRows.slice();
    [next[i], next[j]] = [next[j], next[i]];
    setEditing({ ...editing, flowRows: next });
  };
  const dropRow = (i: number) => {
    if (!editing) return;
    setEditing({ ...editing, flowRows: editing.flowRows.filter((_, j) => j !== i) });
  };
  const addRow = () => {
    if (!editing) return;
    setEditing({
      ...editing,
      flowRows: [...editing.flowRows, {
        rid: nextFlowRid(), broken: false, action: '', purpose: '',
        produces: '', consumes: '', gated_by: [], extra: {},
      }],
    });
  };

  // —— 与后端 `ontology_service._flow_issues` 同口径的本地校验（发布时服务端仍会再校一遍）——
  // 宁阻断勿悬空：存下发布会被阻断的草案却只报「保存成功」= 降级掩盖（no-silent-degradation）。
  const flowProblems: string[] = [];
  const flowWarnings: string[] = [];
  if (editing) {
    const actionKeys = new Set(actOptions.map((o) => o.value.trim().toLowerCase()).filter(Boolean));
    const usesActions = new Set(editing.uses_actions.map((x) => String(x || '').trim().toLowerCase()));
    const ruleKeys = new Set(ruleOptions.map((o) => o.value.trim().toLowerCase()).filter(Boolean));
    const usesRules = new Set(editing.uses_rules.map((x) => String(x || '').trim().toLowerCase()));
    const produced = new Set<string>();
    editing.flowRows.forEach((row, i) => {
      const n = i + 1;
      if (row.broken) { flowProblems.push(t('k_d42ae65391', { p0: n })); return; }
      const act = row.action.trim();
      if (!act) flowProblems.push(t('k_2ac1c397da', { p0: n }));
      else if (!actionKeys.has(act.toLowerCase())) flowProblems.push(t('k_05d0f96b46', { p0: n, p1: act }));
      else if (!usesActions.has(act.toLowerCase())) flowProblems.push(t('k_882c533dc2', { p0: n, p1: act }));
      if (!row.purpose.trim()) flowProblems.push(t('k_6c7af05a6e', { p0: n }));
      if (row.gatedByRaw !== undefined) flowProblems.push(t('k_56e8f1a83f', { p0: n }));
      for (const raw of row.gated_by) {
        const rk = raw.trim();
        if (!rk) continue;
        if (!ruleKeys.has(rk.toLowerCase())) flowProblems.push(t('k_8e299f7336', { p0: n, p1: rk }));
        else if (!usesRules.has(rk.toLowerCase())) flowProblems.push(t('k_6e601ff78f', { p0: n, p1: rk }));
      }
      // 串联：只能消费「更早步骤」的产出（与后端同一迭代内先查 consumes 再记 produces）
      const need = row.consumes.trim();
      if (need && !produced.has(need)) flowProblems.push(t('k_ffaef35570', { p0: n, p1: need }));
      const got = row.produces.trim();
      if (got) produced.add(got);
      const unknown = Object.keys(row.extra);
      if (unknown.length) flowWarnings.push(t('k_6f4a3b6556', { p0: n, p1: unknown.join('、') }));
    });
  }

  const submit = () => {
    if (!editing || !editing.key.trim() || flowProblems.length) return;
    applyEdit(jsonContent, (d) => {
      d.scenarios = d.scenarios || [];
      const payload: any = {
        key: editing.key.trim(), title: editing.title.trim() || editing.key.trim(),
        goal: editing.goal.trim(), uses_objects: editing.uses_objects,
        uses_actions: editing.uses_actions, uses_rules: editing.uses_rules,
        eval_seed: editing.eval_seed.split('\n').map((x) => x.trim()).filter(Boolean),
      };
      // 场景路由（单源/跨源）：object_keys 从 uses_objects 的对象 route 自动映射，
      // 不猜绑定；未选路由源时置 undefined（spread 后丢弃，等效删除旧 route）。
      if (editing.route_sources.length) {
        const routeByKey: Record<string, any> = {};
        (Array.isArray(d.objects) ? d.objects : []).forEach((o: any) => {
          // 写入口与读边界同一口径：存量 doc 只有 object_key 时 `o.key` 为空，路由会被静默丢掉
          const k = resolveObjectKey(o);
          if (k && o.route) routeByKey[k] = o.route;
        });
        payload.route = {
          sources: editing.route_sources.map((name) => {
            const rs = editing.uses_objects
              .map((k) => routeByKey[k])
              .filter((r: any) => r && r.source_ontology === name);
            return {
              source_ontology: name,
              datasource_name: ((rs.find((r: any) => r?.datasource_name) as any) || {}).datasource_name || '',
              object_keys: Array.from(new Set(rs.map((r: any) => r?.object_key).filter(Boolean))),
            };
          }),
          ...(editing.join_hint.trim() ? { join_hint: editing.join_hint.trim() } : {}),
        };
      } else {
        payload.route = undefined;
      }
      // 任务流：空 = 不写 flow 键（空数组服务端判 error）；已有未知键由 writeFlowRows 原样带回
      payload.flow = writeFlowRows(editing.flowRows);
      if (editing.mode === 'edit' && editing.origKey) {
        const idx = d.scenarios.findIndex((s: any) => s.key === editing.origKey);
        if (idx >= 0) d.scenarios[idx] = { ...d.scenarios[idx], ...payload };
        else d.scenarios.push(payload);
      } else {
        d.scenarios.push(payload);
      }
    }, onSave);
    setEditing(null);
  };

  const remove = (skey: string) => {
    if (readonly) return;
    if (!window.confirm(t('k_eef5c7f5c8', { p0: skey }))) return;
    applyEdit(jsonContent, (d) => {
      d.scenarios = (d.scenarios || []).filter((s: any) => s.key !== skey);
    }, onSave);
  };

  return (
    <ScrollArea className="h-full">
      <div className="p-4">
        <TabToolbar title={t("k_b1d78e638d")} count={scenarios.length} unit={t('k_a256b2d857')}
          createLabel={t('k_a5cab13a74')}
          onCreate={readonly ? undefined : () => setEditing({
            mode: 'create', key: '', title: '', goal: '',
            uses_objects: [], uses_actions: [], uses_rules: [], eval_seed: '',
            route_sources: [], join_hint: '', flowRows: [], flowInvalidShape: false,
          })} />
        <ObjectIssuesBanner issues={issues} />
        {scenarios.length === 0 && <M234Empty hint={t('k_792634f3c2')} />}
        <div className="space-y-2">
          {scenarios.map((s) => (
            <div key={s.key} className="border rounded-lg p-3">
              <div className="flex items-center">
                <div className="text-sm font-medium">
                  {s.title || s.key}
                  <span className="text-xs text-muted-foreground ml-2">{s.key}</span>
                </div>
                {!readonly && (
                  <ItemOps
                    onEdit={() => {
                      const fl = readFlowRows(s);
                      setEditing({
                        mode: 'edit', origKey: s.key, key: s.key || '', title: s.title || '',
                        goal: s.goal || '', uses_objects: s.uses_objects || [],
                        uses_actions: s.uses_actions || [], uses_rules: s.uses_rules || [],
                        eval_seed: (s.eval_seed || []).join('\n'),
                        route_sources: (s.route?.sources || []).map((e) => e.source_ontology || '').filter(Boolean),
                        join_hint: s.route?.join_hint || '',
                        flowRows: fl.rows, flowInvalidShape: fl.invalidShape,
                      });
                    }}
                    onDelete={() => remove(s.key || '')} />
                )}
              </div>
              {s.goal && <div className="text-sm text-muted-foreground mt-1">{s.goal}</div>}
              <div className="flex flex-wrap gap-1.5 mt-2">
                {(s.uses_objects || []).map((x) => <Badge key={`o${x}`} variant="secondary">{t('k_21277ce209', { p0: x })}</Badge>)}
                {(s.uses_actions || []).map((x) => <Badge key={`a${x}`} variant="secondary">{t('k_1c3f28486c', { p0: x })}</Badge>)}
                {(s.uses_rules || []).map((x) => <Badge key={`r${x}`} variant="secondary">{t('k_46dbc21389', { p0: x })}</Badge>)}
              </div>
              {(s.route?.sources || []).length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5 mt-2">
                  {(s.route!.sources || []).map((e) => (
                    <Badge key={e.source_ontology} variant="outline" className="text-[10px]">
                      {t('k_88b42b4ce6', { p0: e.source_ontology, p1: e.object_keys?.length ? ` · ${e.object_keys.join('/')}` : '' })}
                    </Badge>
                  ))}
                  {s.route!.join_hint && (
                    <span className="text-xs text-muted-foreground">{t('k_c3c35a7ce9', { p0: s.route!.join_hint })}</span>
                  )}
                </div>
              )}
              {(s.eval_seed || []).length > 0 && (
                <div className="text-xs text-muted-foreground mt-1.5">
                  {t('k_685ecdeb53', { p0: s.eval_seed!.join(' / ') })}
                </div>
              )}
              {(() => {
                // 任务流只读展示：结构非法（flow 非数组 / 步骤非对象）必须显式报错，不静默不渲染
                const { steps, invalid } = flowStepsOf(s);
                if (!steps.length && !invalid) return null;
                return (
                  <div className="mt-2 space-y-1">
                    <Badge variant="outline" className="text-[10px]">{t('k_b5b345e0ee', { p0: steps.length })}</Badge>
                    {invalid && <p className="text-xs text-destructive">{t('k_83b276b8e3')}</p>}
                    {steps.map((st: any, i: number) => {
                      if (!st || typeof st !== 'object' || Array.isArray(st)) {
                        return <p key={i} className="text-xs text-destructive">{t('k_d42ae65391', { p0: i + 1 })}</p>;
                      }
                      const act = String(st.action || '');
                      return (
                        <div key={i} className="flex flex-wrap items-center gap-1.5 text-xs">
                          <span className="text-muted-foreground">{t('k_5eaf2d5db8', { p0: i + 1 })}</span>
                          <span className="font-medium">{actLabel(act) || act || '—'}</span>
                          {st.purpose ? <span className="text-muted-foreground">· {String(st.purpose)}</span> : null}
                          {st.produces ? <Badge variant="secondary" className="text-[10px]">{t('k_6931bb1da1')}：{String(st.produces)}</Badge> : null}
                          {st.consumes ? <Badge variant="secondary" className="text-[10px]">{t('k_6860b943a9')}：{String(st.consumes)}</Badge> : null}
                          {(Array.isArray(st.gated_by) ? st.gated_by : []).map((rk: any, j: number) => (
                            <Badge key={`g${j}`} variant="outline" className="text-[10px]">{t('k_918e3896ae')}：{String(rk)}</Badge>
                          ))}
                        </div>
                      );
                    })}
                  </div>
                );
              })()}
            </div>
          ))}
        </div>
      </div>

      <Dialog open={!readonly && !!editing} onOpenChange={(v) => !v && setEditing(null)}>
        <DialogContent className="max-w-xl max-h-[88vh] overflow-y-auto overflow-x-hidden">
          <DialogHeader>
            <DialogTitle>{editing?.mode === 'edit' ? t('k_583eb8ba99') : t('k_a5cab13a74')}</DialogTitle>
          </DialogHeader>
          {editing && (
            <div className="space-y-3 min-w-0">
              <div className="grid grid-cols-2 gap-3">
                <Field label={t('k_bacfe3ad20')}>
                  <Input value={editing.key} disabled={editing.mode === 'edit'}
                    onChange={(e) => setEditing({ ...editing, key: e.target.value })} />
                </Field>
                <Field label={t("k_bb3094d4f8")}>
                  <Input value={editing.title} placeholder={t("k_1c83c57183")}
                    onChange={(e) => setEditing({ ...editing, title: e.target.value })} />
                </Field>
              </div>
              <Field label={t("k_941f08313a")}>
                <Input value={editing.goal} placeholder={t("k_81f799fe01")}
                  onChange={(e) => setEditing({ ...editing, goal: e.target.value })} />
              </Field>
              <FormSection title={t("k_55ef356fe5")} hint={t('k_1b8abac041')}>
                <Field label={t("k_a25c9c51df")}>
                  <CheckList options={objOptions} value={editing.uses_objects} empty={t('k_4c2bfa7fb6')}
                    onChange={(v) => setEditing({ ...editing, uses_objects: v })} />
                </Field>
                <Field label={t("k_fe49fdf2be")}>
                  <CheckList options={actOptions} value={editing.uses_actions} empty={t('k_c42f0232ba')}
                    onChange={(v) => setEditing({ ...editing, uses_actions: v })} />
                </Field>
                <Field label={t("k_fedd386c5c")}>
                  <CheckList options={ruleOptions} value={editing.uses_rules} empty={t('k_164947fc67')}
                    onChange={(v) => setEditing({ ...editing, uses_rules: v })} />
                </Field>
              </FormSection>
              <FormSection title={t("k_37f8e66df7")} hint={t('k_50b1b03a9f')}>
                <Field label={t("k_059c632309")}>
                  <Textarea rows={3} value={editing.eval_seed} placeholder={t('k_e57725f322')}
                    onChange={(e) => setEditing({ ...editing, eval_seed: e.target.value })} />
                </Field>
              </FormSection>
              <FormSection title={t("k_73785c79b8")} hint={t('k_e0e7c09e35')}>
                <Field label={t("k_1704ee052c")}>
                  <CheckList options={srcOptions} value={editing.route_sources} empty={t('k_d922dcc2f6')}
                    onChange={(v) => setEditing({ ...editing, route_sources: v })} />
                </Field>
                <Field label={t('k_009ae3480c')}>
                  <Input value={editing.join_hint} placeholder={t("k_bdce2e1691")}
                    onChange={(e) => setEditing({ ...editing, join_hint: e.target.value })} />
                </Field>
              </FormSection>
              <FormSection title={t('k_07e2be8ca2')} hint={t('k_f6c5a9f4c1')}>
                {editing.flowInvalidShape && (
                  <p className="text-[11px] text-destructive">{t('k_83b276b8e3')}</p>
                )}
                {editing.flowRows.length === 0 && (
                  <p className="text-[11px] text-muted-foreground">{t('k_d40177ee0e')}</p>
                )}
                {editing.flowRows.map((row, i) => (
                  <div key={row.rid} className="border rounded-md p-2 space-y-2">
                    <div className="flex items-center gap-1">
                      <Badge variant="outline" className="text-[10px]">{t('k_5eaf2d5db8', { p0: i + 1 })}</Badge>
                      <div className="ml-auto flex items-center gap-1">
                        <Button variant="ghost" size="icon" className="h-7 w-7" title={t('k_8a0c839791')}
                          disabled={i === 0} onClick={() => moveRow(i, -1)}>
                          <ArrowUp className="h-3.5 w-3.5" />
                        </Button>
                        <Button variant="ghost" size="icon" className="h-7 w-7" title={t('k_05c46fa3b7')}
                          disabled={i === editing.flowRows.length - 1} onClick={() => moveRow(i, 1)}>
                          <ArrowDown className="h-3.5 w-3.5" />
                        </Button>
                        <Button variant="ghost" size="icon" className="h-7 w-7 text-destructive"
                          title={t('k_3a4b3d32b1')} onClick={() => dropRow(i)}>
                          <Trash2 className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    </div>
                    {row.broken ? (
                      <p className="text-xs text-destructive">{t('k_d42ae65391', { p0: i + 1 })}</p>
                    ) : (
                      <>
                        <Field label={t('k_d9d9827827')}>
                          <Select value={row.action || undefined}
                            onValueChange={(v) => patchRow(i, { action: v })}>
                            <SelectTrigger><SelectValue placeholder={t('k_d9d9827827')} /></SelectTrigger>
                            <SelectContent>
                              {/* 悬空动作：选项里没有它，补一个只读项让原值看得见（不静默清空） */}
                              {row.action && !actOptions.some((o) => o.value === row.action) && (
                                <SelectItem value={row.action} disabled>{row.action}</SelectItem>
                              )}
                              {actOptions.map((a) => <SelectItem key={a.value} value={a.value}>{a.label}</SelectItem>)}
                            </SelectContent>
                          </Select>
                        </Field>
                        <Field label={t('k_eb31b20c32')}>
                          <Input value={row.purpose}
                            onChange={(e) => patchRow(i, { purpose: e.target.value })} />
                        </Field>
                        <div className="grid grid-cols-2 gap-2">
                          <Field label={t('k_89256a7dd6')}>
                            <Input value={row.produces}
                              onChange={(e) => patchRow(i, { produces: e.target.value })} />
                          </Field>
                          <Field label={t('k_5ab62f6979')}>
                            <Input value={row.consumes}
                              onChange={(e) => patchRow(i, { consumes: e.target.value })} />
                          </Field>
                        </div>
                        <Field label={t('k_abac20fb58')}>
                          <CheckList options={ruleOptions} value={row.gated_by} empty={t('k_164947fc67')}
                            onChange={(v) => patchRow(i, { gated_by: v, gatedByRaw: undefined })} />
                        </Field>
                      </>
                    )}
                  </div>
                ))}
                <Button variant="outline" size="sm" onClick={addRow}>{t('k_926319d436')}</Button>
              </FormSection>
              {flowProblems.length > 0 && (
                <div className="rounded-md border border-destructive/40 bg-destructive/5 p-2">
                  <div className="flex items-start gap-2 text-xs text-destructive">
                    <AlertTriangle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
                    <div className="space-y-0.5 min-w-0">
                      <div>{t('k_16ec7cdcb3', { p0: flowProblems.length })}</div>
                      {flowProblems.map((p, i) => <div key={i}>· {p}</div>)}
                    </div>
                  </div>
                </div>
              )}
              {flowWarnings.length > 0 && (
                <div className="rounded-md border border-amber-500/40 bg-amber-500/5 p-2">
                  <div className="flex items-start gap-2 text-xs text-amber-600">
                    <AlertTriangle className="h-3.5 w-3.5 mt-0.5 shrink-0" />
                    <div className="space-y-0.5 min-w-0">
                      {flowWarnings.map((p, i) => <div key={i}>· {p}</div>)}
                    </div>
                  </div>
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditing(null)}>{t("k_4d0b4688c7")}</Button>
            <Button onClick={submit} disabled={!editing?.key.trim() || flowProblems.length > 0}>{t("k_fadf24dbc5")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </ScrollArea>
  );
}

/** 哨兵项前缀：漂移列不在这张表的实存列里，拿它当 Select value 会渲染成空（看着像被清空）。
 *  用显式的「不修改（当前 x）」项承载保持原值：既不假装选中一个不存在的列，也不让行变空。 */
const KEEP_COLUMN_PREFIX = '__keep__::';

/** 「不绑定物理列」哨兵项：该表确实没有这个概念时，把属性列清空是唯一诚实的写法。
 *  留着指向不存在列的映射更坏：planner 会把它编译进 SQL，取数直接报错；
 *  页面也因此永远挂着修不掉的红旗（引导指向一个改了也没用的操作）。
 *  属性定义与业务名保留，只是不再声称绑到某个物理列（column_map 少一项，解析时回抛候选）。 */
const NONE_COLUMN_VALUE = '__none__::';

/** 属性行草稿（弹窗内可新增/删除/改名/改列，提交时整体写回 doc.properties）。
 *  origIndex 指向 doc 里的原属性行：有它才谈得上「删除」，且原行的额外字段
 *  （is_key/description/enum 等）原样保留；新增行没有它，类型按列元数据带出。 */
export type PropRow = {
  rid: string;
  name: string;
  column: string;
  type?: string;
  origIndex?: number;
};

/** 原属性的身份名（与后端 `_prop_identity_names` 同口径：name > display_name > column）。
 *  删除声明必须用这个身份名，否则服务端护栏认不出“这是被点名的删除”而照旧阻断。 */
export function propIdentityName(p: any): string {
  for (const k of ['name', 'display_name', 'column']) {
    const v = String(p?.[k] ?? '').trim();
    if (v) return v;
  }
  return '';
}

let _propRowSeed = 0;

/** doc.properties → 弹窗行草稿（新增/删除/改名都在这一层做，提交时回写）。 */
export function toPropRows(properties: any[]): PropRow[] {
  return (properties || []).map((p, i) => ({
    rid: `p${++_propRowSeed}`,
    name: String(p?.name ?? p?.display_name ?? ''),
    column: String(p?.column ?? ''),
    type: String(p?.type ?? p?.data_type ?? ''),
    origIndex: i,
  }));
}

/** 属性清单编辑器（「编辑对象」弹窗内）：新增 / 删除 / 改业务名 / 改物理列。
 *
 *  为什么必须可增删：换库/改表后服务端会判出「列不存在」并亮「列待修」徽标，
 *  而此前页面只把**已有**属性行的列重选一遍 —— 新表多出来的列登记不进来，
 *  没意义的属性也删不掉（只能改草案 JSON，而草案 JSON 视图只读）。
 *  删除走 doc 顶层 `_declared_removals` 显式声明：后端护栏只放行被点名删除的属性，
 *  其余“属性无故消失”照旧阻断（宁阻断勿损毁不打折）。
 *  候选来自列元数据（与漂移判定同源），选择用选择框而非手输列名（ui-resource-display）。 */
function PropertyColumnEditor({ modelId, objectKey, table, rows, drift, onRowsChange }: {
  modelId: number;
  objectKey: string;
  /** 弹窗内当前表名覆盖值；空 = 由服务端按生效部署绑定行 → doc primary_table 解析 */
  table: string;
  rows: PropRow[];
  drift: PropertyDriftEntry[];
  onRowsChange: (rows: PropRow[]) => void;
}) {
  const { t } = useTranslation('ui');
  const [cols, setCols] = useState<ObjectColumnOption[]>([]);
  const [resolvedTable, setResolvedTable] = useState('');
  const [note, setNote] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError('');
    // 表名是同一弹窗里的输入框：防逐字符重拉候选（350ms 防抖）
    const timer = setTimeout(() => {
      ontologyApi.objectColumns(modelId, objectKey, table)
        .then(({ data }) => {
          if (cancelled) return;
          setCols(Array.isArray(data?.columns) ? data.columns : []);
          setResolvedTable(String(data?.table || ''));
          setNote(String(data?.note || ''));
          setLoading(false);
        })
        .catch((e: any) => {
          if (cancelled) return;
          setCols([]);
          setNote('');
          // 拿不到候选必须出声：静默当作“没列可改”会把漂移留到线上错数才暴露
          setError(String(e?.response?.data?.detail || e?.message || t('k_eb0c1382c1')));
          setLoading(false);
        });
    }, 350);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [modelId, objectKey, table]);

  const names = useMemo(() => cols.map((c) => c.name), [cols]);
  // 表限定写法（`表.列`）剥前缀后才能与候选列名对上；前缀不是本表时保持完整写法（就是待修的那一个）
  const normCurrent = (ref: string) => {
    const s = String(ref || '');
    const dot = s.indexOf('.');
    if (dot > 0 && resolvedTable && s.slice(0, dot).toLowerCase() === resolvedTable.toLowerCase()) {
      return s.slice(dot + 1);
    }
    return s;
  };
  const driftOfRow = (row: PropRow) => drift.find((d) =>
    (d.column && d.column === row.column) || (d.property && d.property === row.name));

  const patchRow = (rid: string, patch: Partial<PropRow>) => {
    onRowsChange(rows.map((r) => (r.rid === rid ? { ...r, ...patch } : r)));
  };
  const removeRow = (rid: string) => onRowsChange(rows.filter((r) => r.rid !== rid));
  const addRow = () => onRowsChange([...rows, { rid: `p${++_propRowSeed}`, name: '', column: '' }]);

  return (
    <div className="rounded-md border p-2">
      <div className="flex items-center gap-1.5 text-xs font-medium mb-1">
        {t('k_ddd8060872', { p0: rows.length })}
        <span className="text-[11px] font-normal text-muted-foreground">{t('k_827281b669')}</span>
      </div>
      {drift.length > 0 && (
        <div className="mb-1.5 rounded border border-amber-500/30 bg-amber-500/5 px-2 py-1 text-[11px] text-amber-700">
          <AlertTriangle className="h-3 w-3 mr-1 inline" />
          {(() => {
            const unv = drift.filter((d) => d.verdict === 'unverified').length;
            const bad = drift.length - unv;
            const seg: string[] = [];
            if (bad) seg.push(t('k_4c9cb60d58', { p0: bad }));
            if (unv) seg.push(t('k_2cac71eab0', { p0: unv }));
            return seg.join(t('k_c4530db333')) + t('k_81b580e835');
          })()}
        </div>
      )}
      {loading && (
        <div className="text-[11px] text-muted-foreground py-1">{t("k_244918077d")}</div>
      )}
      {error && (
        <div className="mb-1.5 rounded border border-red-500/30 bg-red-500/5 px-2 py-1 text-[11px] text-red-600">
          {t('k_237d529482', { p0: error })}</div>
      )}
      {!loading && !error && note && (
        <div className="mb-1.5 rounded border border-amber-500/30 bg-amber-500/5 px-2 py-1 text-[11px] text-amber-700">
          {note}
        </div>
      )}
      <div className="space-y-1 max-h-64 overflow-y-auto pr-1">
        {!loading && rows.length === 0 && (
          <div className="text-[11px] text-muted-foreground py-1">{t('k_2f6d8a1c40')}</div>
        )}
        {!loading && rows.map((row) => {
          const raw = row.column;
          const cur = normCurrent(raw);
          const useSelect = !loading && !error && names.length > 0;
          const bad = !!driftOfRow(row);
          const selected = useSelect
            ? (raw === '' ? NONE_COLUMN_VALUE
              : (names.includes(cur) ? cur : `${KEEP_COLUMN_PREFIX}${raw}`))
            : raw;
          const label = row.name.trim() || t('k_9c3a7e5d12');
          return (
            <div key={row.rid} className="flex items-center gap-1.5">
              <Input value={row.name} aria-label={row.name.trim()
                ? `${row.name.trim()} ${t('k_9c3a7e5d12')}` : t('k_9c3a7e5d12')}
                placeholder={t('k_9c3a7e5d12')}
                onChange={(e) => patchRow(row.rid, { name: e.target.value })}
                className="h-7 w-28 shrink-0 text-[11px]" />
              {useSelect ? (
                <Select value={selected} onValueChange={(v) => {
                  // 「不修改」= 保持原列名不写回（漂移列不在候选里时唯一诚实的选项）
                  if (v.startsWith(KEEP_COLUMN_PREFIX)) return;
                  if (v === NONE_COLUMN_VALUE) { patchRow(row.rid, { column: '' }); return; }
                  const col = cols.find((c) => c.name === v);
                  patchRow(row.rid, { column: v, ...(col?.type ? { type: col.type } : {}) });
                }}>
                  <SelectTrigger aria-label={t('k_66c5f8bce2', { p0: label })}
                    className={`h-7 flex-1 text-[11px] font-mono ${bad ? 'border-red-400 text-red-600' : ''}`}>
                    <SelectValue placeholder={t("k_62a91b82a0")} />
                  </SelectTrigger>
                  <SelectContent>
                    {raw !== '' && !names.includes(cur) && (
                      <SelectItem value={`${KEEP_COLUMN_PREFIX}${raw}`} className="text-[11px]">
                        <span className="text-red-500">{t('k_a5d914a4c5', { p0: raw || t('k_0e223ebb16') })}</span>
                      </SelectItem>
                    )}
                    {(bad || raw === '') && (
                      <SelectItem value={NONE_COLUMN_VALUE} className="text-[11px]">
                        <span className="text-amber-600">{t("k_bde30433cd")}</span>
                      </SelectItem>
                    )}
                    {cols.map((c) => (
                      <SelectItem key={c.name} value={c.name} className="text-[11px]">
                        <span className="font-mono">{c.name}</span>
                        {c.comment && <span className="ml-1.5 text-muted-foreground">{c.comment}</span>}
                        {c.type && <span className="ml-1.5 text-muted-foreground/70">{c.type}</span>}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                // 无候选可枚举（接口失败 / 元数据未同步 / 走数据集）：回退为手填并在上方说明原因
                <Input value={raw} onChange={(e) => patchRow(row.rid, { column: e.target.value })}
                  aria-label={t('k_66c5f8bce2', { p0: label })}
                  className={`h-7 flex-1 text-[11px] font-mono ${bad ? 'border-red-400 text-red-600' : ''}`} />
              )}
              {bad && (
                <Badge variant="outline" className="text-[10px] px-1 h-4 shrink-0 text-red-500 border-red-500/40"
                  title={driftOfRow(row)?.verdict === 'unverified'
                    ? t('k_b60cf7abdb', { p0: raw })
                    : t('k_6f0901b493', { p0: raw, p1: driftOfRow(row)?.table || resolvedTable || t('k_9b93c54366') })}>
                  {driftOfRow(row)?.verdict === 'unverified' ? t('k_a9a5e3e6f1') : t('k_79d66eb6b3')}
                </Badge>
              )}
              <Button type="button" variant="ghost" size="sm"
                aria-label={t('k_8b2f6d4c01', { p0: label })}
                title={t('k_8b2f6d4c01', { p0: label })}
                className="h-7 w-7 p-0 shrink-0 text-muted-foreground hover:text-red-600"
                onClick={() => removeRow(row.rid)}>
                <Trash2 className="h-3.5 w-3.5" />
              </Button>
            </div>
          );
        })}
      </div>
      <div className="mt-1.5 flex items-center gap-2">
        <Button type="button" variant="outline" size="sm" className="h-7 text-[11px]" onClick={addRow}>
          <Plus className="h-3.5 w-3.5 mr-1" />{t('k_7a1e5c3b90')}
        </Button>
        <span className="text-[10px] text-muted-foreground">{t('k_5e9c0d3a21')}</span>
      </div>
    </div>
  );
}

/** 内联新建对象行（对标设计稿 `docs/demo/ontology-modeling-redesign.html` 的 `.inline-new`）。
 *  2026-11-19 拍板：不再弹居中对话框——点「＋ 新建对象」在对象画布顶部就地展开一行，
 *  key / 显示名 / 形状填完即建，回车也能保存（设计稿里已是这个交互）。
 *  业务本体对象的形状描述可选：不绑表（先建概念）/ 绑主表 / 路由到源本体对象；
 *  v0.5 B6b 起物理绑定唯一在部署绑定层（adh_ontology_bindings），**发布级联**才登记绑定行
 *  （对象清单在发布前会显式标「未绑定物理表」）。 */
export function ObjectNewRow({ jsonContent, onSave, onDone, onCancel, modelKind }: {
  jsonContent: string;
  /** opts.stay：建完不跳「变更对比」，留在对象画布继续补属性/路由（设计稿的建完自动选中） */
  onSave: (next: string, opts?: { stay?: boolean }) => void;
  /** 建好后把新对象 key 交回外层（选中它、收起内联行） */
  onDone?: (key: string) => void;
  onCancel: () => void;
  /** 模型行的 kind（真值源）；存量 doc 顶层可能没写 kind */
  modelKind?: string;
}) {
  const { t } = useTranslation('ui');
  const [form, setForm] = useState({ key: '', display_name: '', description: '', primary_table: '' });
  const [shape, setShape] = useState<'none' | 'table' | 'route'>('none');
  const [route, setRoute] = useState<RouteValue>({
    mode: 'object_filter', source_ontology: '', filter_hints: [],
  });

  let docKind = '';
  try { docKind = String(JSON.parse(jsonContent || '{}').kind || ''); } catch { /* 非法 JSON：按模型行 kind */ }
  const isBusiness = (modelKind || docKind) === 'business';

  const submit = () => {
    const key = form.key.trim();
    if (!key) return;
    let doc: any;
    try {
      doc = JSON.parse(jsonContent || '{}');
    } catch {
      return;
    }
    doc.objects = doc.objects || [];
    // 查重按归一后的对象身份（不是裸 o.key）：存量 doc 只有 object_key 时，
    // 按 o.key 比永远不命中 → 同名对象被重复 push，保存才被服务端判重拒掉（错在更早的环节）。
    if (findObjectIndex(doc.objects, key) >= 0) {
      window.alert(t('k_afdc4db8f4', { p0: key }));
      return;
    }
    const srcName = route.source_ontology.trim();
    const table = form.primary_table.trim();
    const hints = (route.filter_hints || []).filter((h) => h.dimension.trim());
    doc.objects.push({
      key,
      display_name: form.display_name.trim() || key,
      description: form.description.trim(),
      ...(shape === 'route' && isBusiness && srcName
        ? {
            route: {
              mode: route.mode,
              source_ontology: srcName,
              datasource_name: route.datasource_name || '',
              ...(route.mode === 'object_filter' && route.object_key
                ? { object_key: route.object_key } : {}),
              ...(hints.length ? { filter_hints: hints } : {}),
            },
          }
        : {}),
      ...(shape === 'table' && table ? { primary_table: table } : {}),
      properties: [], links: [],
    });
    onSave(JSON.stringify(doc, null, 2), { stay: true });
    setForm({ key: '', display_name: '', description: '', primary_table: '' });
    setRoute({ mode: 'object_filter', source_ontology: '', filter_hints: [] });
    onDone?.(key);
  };

  return (
    <div className="rounded-lg border border-primary/30 bg-primary/5 p-2">
      <div className="flex flex-wrap items-center gap-2">
        <Input autoFocus value={form.key} className="h-7 w-52 text-xs"
          placeholder={t('k_90675ca431')}
          onChange={(e) => setForm({ ...form, key: e.target.value })}
          onKeyDown={(e) => { if (e.key === 'Enter') submit(); }} />
        <Input value={form.display_name} className="h-7 w-44 text-xs"
          placeholder={t('k_992c065229')}
          onChange={(e) => setForm({ ...form, display_name: e.target.value })}
          onKeyDown={(e) => { if (e.key === 'Enter') submit(); }} />
        <Select value={shape} onValueChange={(v) => setShape(v as 'none' | 'table' | 'route')}>
          <SelectTrigger className="h-7 w-48 text-xs" aria-label={t('k_f99ecd29c4')}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="none" className="text-xs">{t('k_edb62a49ac')}</SelectItem>
            <SelectItem value="table" className="text-xs">{t('k_a37b8e6c69')}</SelectItem>
            {isBusiness && (
              <SelectItem value="route" className="text-xs">{t('k_2683f8829a')}</SelectItem>
            )}
          </SelectContent>
        </Select>
        <Button size="sm" className="h-7 text-xs" onClick={submit} disabled={!form.key.trim()}>
          {t('k_7cacf6d9ea')}
        </Button>
        <Button size="sm" variant="ghost" className="h-7 text-xs" onClick={onCancel}>
          {t('k_4d0b4688c7')}
        </Button>
        <span className="text-[11px] text-muted-foreground">{t('k_1b116e9be5')}</span>
      </div>
      <div className="mt-2 flex flex-wrap items-end gap-2">
        <Field label={t('k_581778ce60')}>
          <Input value={form.description} className="h-7 w-72 text-xs"
            onChange={(e) => setForm({ ...form, description: e.target.value })} />
        </Field>
        {shape === 'table' && (
          <Field label={isBusiness ? t('k_df45ea2b1f') : t('k_d87c90f8b0')}>
            <Input value={form.primary_table} className="h-7 w-64 text-xs"
              placeholder={t('k_45fd0871f6')}
              onChange={(e) => setForm({ ...form, primary_table: e.target.value })} />
          </Field>
        )}
      </div>
      {shape === 'route' && isBusiness && (
        // 形状选「路由到源本体对象」时才就地展开路由编辑器（不选就不占版面）
        <div className="mt-2"><RouteEditor value={route} onChange={setRoute} /></div>
      )}
    </div>
  );
}

/** 编辑已有对象（标量字段 + 别名 + 路由/主表 + 属性列映射）。
 *  2026-10-27 拍板：废除「修改仅 AS-BOT」硬禁令，用户侧开放页面内编辑。
 *  2026-11-19 拍板：改为**右侧检查器就地编辑**，不再弹居中对话框
 *  （弹窗盖住对象上下文，改一处字段要来回关开；检查器本来就常驻在对象右侧）。
 *  与新建同一落库路径：改 canonical doc → saveDraft（存草案，两段式第一段），
 *  发布才级联生效；关系不在本表单（保留原值，量大且由 AS-BOT/JSON 维护）。
 *  属性列映射在本表单（不开放就只能改草案 JSON，而草案 JSON 视图只读 →「列待修」无修入口）。
 *  对象形状：已声明 route 的业务对象编路由，其余（含存量直绑物理表的业务对象）编 primary_table。 */
export function ObjectEditPanel({ jsonContent, onSave, target, modelKind, modelId, boundTable, drift, onCancel }: {
  jsonContent: string;
  onSave: (next: string) => void;
  /** 模型行的 kind（真值源）；存量 doc 顶层可能没写 kind，缺它时会把业务本体当源本体表单 */
  modelKind?: string;
  /** 模型 id：传入才渲染属性列映射（列候选需要按模型自有源/部署绑定解析） */
  modelId?: number;
  /** 生效部署绑定层的物理表（doc 没写 primary_table 时作为当前表名展示） */
  boundTable?: string;
  /** 该对象的属性列漂移清单（服务端实时判），用于标红待修行 */
  drift?: PropertyDriftEntry[];
  target: {
    key: string; display_name?: string; description?: string; aliases?: string[];
    primary_table?: string;
    properties?: { column?: string; name?: string; type?: string }[];
    route?: { mode?: string; source_ontology?: string; datasource_name?: string;
      object_key?: string; filter_hints?: { dimension?: string; examples?: string[] }[] };
  };
  /** 退出就地编辑（取消，或保存后由调用方把检查器切回展示态） */
  onCancel: () => void;
}) {
  const { t } = useTranslation('ui');
  const [form, setForm] = useState(() => ({
    display_name: target.display_name || '',
    description: target.description || '',
    aliases: (target.aliases || []).join(', '),
    primary_table: target.primary_table || boundTable || '',
  }));
  // 属性清单草稿（新增/删除/改名/改列）：只存本地，点「保存为草案」才写回 doc
  const [propRows, setPropRows] = useState<PropRow[]>(() => toPropRows(target.properties || []));
  const initRoute = (): RouteValue => ({
    mode: target.route?.mode === 'source' ? 'source' : 'object_filter',
    source_ontology: target.route?.source_ontology || '',
    datasource_name: target.route?.datasource_name || '',
    object_key: target.route?.object_key || '',
    filter_hints: (target.route?.filter_hints || [])
      .map((h) => ({ dimension: h.dimension || '', examples: h.examples || [] })),
  });
  const [route, setRoute] = useState<RouteValue>(initRoute);

  // kind 真值源是模型行，doc.kind 只兜底（后端 save_draft 才把 kind 补写进 doc，
  // 存量正文里根本没有该字段）。
  let docKind = '';
  try { docKind = String(JSON.parse(jsonContent || '{}').kind || ''); } catch { /* 非法 JSON：按模型行 kind */ }
  const isBusiness = (modelKind || docKind) === 'business';
  // 路由编辑器只在对象**已声明 route** 时出现：v0.5 起业务契约的 route 层不再是强制校验
  // （服务端 find_business_route_issues 已退役），存量直绑物理表的业务对象若被强制补路由，
  // 等于给「编辑」新加门槛 → 一个也改不动。未声明 route 的对象按物理表编辑。
  const editRoute = isBusiness && !!target.route;
  // 属性清单：非路由对象都可编（含 0 属性的新对象——旧口径要求“已有属性”才渲染，
  // 结果是新对象永远补不进属性）；路由对象物理列在源本体上。需 modelId 才能拉列候选
  const showColumnMap = !!modelId && !editRoute;

  // 进入另一个对象的编辑时重置表单。不把 boundTable 列入依赖：检查器就地编辑期间
  // 部署绑定若晚到，重置会把用户刚敲的内容抹掉（弹窗时代该风险被“打开即加载完”掩盖）。
  useEffect(() => {
    setForm({
      display_name: target.display_name || '',
      description: target.description || '',
      aliases: (target.aliases || []).join(', '),
      primary_table: target.primary_table || boundTable || '',
    });
    setRoute(initRoute());
    setPropRows(toPropRows(target.properties || []));
  }, [target.key]);  // eslint-disable-line react-hooks/exhaustive-deps

  const submit = () => {
    const key = target.key.trim();
    if (!key) return;
    const srcName = route.source_ontology.trim();
    let doc: any;
    try { doc = JSON.parse(jsonContent || '{}'); } catch { return; }
    // 定位按归一后的对象身份：存量 doc 用旧字段名 object_key/name，展示层已归一出 key，
    // 写入口若只认 o.key 就会假报「对象不存在」并把保存静默中止（历史缺陷）。
    const idx = findObjectIndex(doc.objects, key);
    if (idx < 0) {
      window.alert(t('k_5fdc26f2d8', { p0: target.display_name || key, p1: key }));
      return;
    }
    const hints = (route.filter_hints || []).filter((h) => h.dimension.trim());
    const next = { ...doc.objects[idx] };
    // 标量写回同步旧别名字段（doc 里不留 name/display_name 互相矛盾的两份值）
    writeObjectField(next, 'display_name', form.display_name.trim() || key);
    next.description = form.description.trim();
    next.aliases = form.aliases.split(',').map((s) => s.trim()).filter(Boolean);
    // 属性清单写回：新增/删除/改名/改列都在这里落地。
    // 原行（origIndex）的额外字段（is_key/description/enum/别名）原样保留，只覆盖改过的
    // name/column；新行按列元数据带出 type。空行（无业务名无物理列）不落库。
    const origProps: any[] = Array.isArray(doc.objects[idx].properties)
      ? doc.objects[idx].properties : [];
    const keptIdx = new Set(propRows.map((r) => r.origIndex)
      .filter((i): i is number => typeof i === 'number'));
    const nextProps = propRows.map((r) => {
      const name = r.name.trim();
      if (r.origIndex !== undefined && origProps[r.origIndex]) {
        const base = { ...origProps[r.origIndex] };
        // 存量 doc 里两种属性形状（name / display_name、column / key）都要跟原形状写，
        // 否则改一个名字就多出一份矛盾字段（_prop_identity_names 会优先看 name）。
        if (name) {
          if ('display_name' in base && !('name' in base)) base.display_name = name;
          else base.name = name;
        }
        if (r.column !== String(base.column ?? '')) base.column = r.column;
        if (r.type && !base.type && !base.data_type) base.type = r.type;
        return base;
      }
      return { column: r.column, name, ...(r.type ? { type: r.type } : {}) };
    }).filter((p) => String(p.name || p.column || '').trim());
    next.properties = nextProps;
    // 被删掉的原属性名必须**显式声明**（后端护栏按“属性名消失”阻断，未声明一律拒）：
    // 声明只放行点名删除，其他“整份覆盖顺手抹掉”照旧拦截（宁阻断勿损毁不打折）。
    const removed = origProps
      .map((p, i) => (keptIdx.has(i) ? '' : propIdentityName(p)))
      .filter((n) => !!n);
    const decl = { ...((doc as any)._declared_removals || {}) };
    const declKey = String(next.key || target.key);
    if (removed.length) decl[declKey] = removed;
    else delete decl[declKey];
    if (Object.keys(decl).length) (doc as any)._declared_removals = decl;
    else delete (doc as any)._declared_removals;
    if (!editRoute) {
      if (form.primary_table.trim()) next.primary_table = form.primary_table.trim();
      else delete next.primary_table;
    } else if (srcName) {
      next.route = {
        mode: route.mode,
        source_ontology: srcName,
        datasource_name: route.datasource_name || '',
        ...(route.mode === 'object_filter' && route.object_key ? { object_key: route.object_key } : {}),
        ...(hints.length ? { filter_hints: hints } : {}),
      };
    }
    // editRoute 但未选源（选框无「清空」项，只可能是存量 route 缺 source_ontology 的脏数据）：
    // 保留原声明不静默抹掉，也不阻止用户改显示名/描述（否则脏数据会让对象彻底改不动）
    doc.objects[idx] = next;
    onSave(JSON.stringify(doc, null, 2));
  };

  return (
    <div className="rounded-lg border bg-background">
      {/* 检查器就地编辑：头部即操作区，取消/保存在视线内，无需滚到弹窗底部 */}
      <div className="flex items-center gap-2 border-b px-3 py-2">
        <Pencil className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        <span className="text-sm font-medium truncate">
          {t('k_49030f2381', { p0: target.display_name || target.key })}
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-2">
          <Button size="sm" variant="outline" onClick={onCancel}>{t("k_4d0b4688c7")}</Button>
          <Button size="sm" onClick={submit}>{t("k_7cacf6d9ea")}</Button>
        </span>
      </div>
      <div className="space-y-3 p-3">
        <Field label={t("k_90675ca431")}>
          <Input value={target.key} readOnly disabled />
        </Field>
        <Field label={t("k_c35a132911")}>
          <Input value={form.display_name} placeholder={t("k_992c065229")}
            onChange={(e) => setForm({ ...form, display_name: e.target.value })} />
        </Field>
        <Field label={t("k_e1ddcc8f96")}>
          <Input value={form.aliases} placeholder={t('k_72ce31f7e4')}
            onChange={(e) => setForm({ ...form, aliases: e.target.value })} />
        </Field>
        <Field label={t("k_581778ce60")}>
          <Textarea rows={2} value={form.description}
            onChange={(e) => setForm({ ...form, description: e.target.value })} />
        </Field>
        {editRoute ? (
          <RouteEditor value={route} onChange={setRoute} />
        ) : (
          <Field label={t('k_f8b7cb9d18')}>
            <Input value={form.primary_table} placeholder={t('k_45fd0871f6')}
              onChange={(e) => setForm({ ...form, primary_table: e.target.value })} />
          </Field>
        )}
        {showColumnMap && (
          <PropertyColumnEditor modelId={Number(modelId)} objectKey={target.key}
            // 候选永远跟着表单里看到的表名走（所见即所校）；留空则服务端按部署绑定行 → doc 解析
            table={form.primary_table.trim()}
            rows={propRows} drift={drift || []}
            onRowsChange={setPropRows} />
        )}
      </div>
    </div>
  );
}
