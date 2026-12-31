import { useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { toast } from '@/lib/toast';
import client from '@/api/client';
import { Plus, Search, Star, MoreHorizontal, Edit, Eye, Play, Copy, Settings, ArrowUp, ArrowDown, Trash2, LayoutDashboard, Users } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { TOGGLE_ACTIVE_CLASS } from '@/lib/toggleState';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import { Switch } from '@/components/ui/switch';
import { Label } from '@/components/ui/label';
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter } from '@/components/ui/dialog';
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger, DropdownMenuSeparator } from '@/components/ui/dropdown-menu';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { useDashboardStore, normalizeDashboard, DASHBOARD_STATUS_MAP, type Dashboard as DashboardModel, type DashboardListFilters, type DashboardParam, type PageParam, type DashboardStatus } from '@/stores/dashboardStore';
import { useCancelChartRefreshOnLeave } from '@/hooks/useCancelChartRefreshOnLeave';
import PaginationBar from '@/components/PaginationBar';
import { useAuthStore } from '@/stores/authStore';
import { DashboardThumbnail } from '@/components/DashboardCanvas';
import { DashboardThumbnailFrame } from '@/components/DashboardThumbnailFrame';
import DashboardExportImport from '@/components/DashboardExportImport';
import DashboardGroupsAdmin from '@/components/DashboardGroupsAdmin';
import DashboardTemplates from '@/components/DashboardTemplates';
import DashboardParamsManager from '@/components/editor/DashboardParamsManager';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import { useThemeStore } from '@/stores/themeStore';
import { applyScreenComponent, filterBarConfigOf, themePackExact, type FilterBarConfig } from '@/lib/dashboardDesign';
import { useTranslation } from 'react-i18next';
import { t , t as tr } from '@/i18n/runtime';

export default function Dashboard() {
  const { t } = useTranslation('ui');
  const store = useDashboardStore();
  const library = useVisLibrary();
  const theme = useThemeStore(s => s.theme);
  const navigate = useNavigate();
  const location = useLocation();
  const { workspaceId } = useParams();
  // 搜索框的即时值：防抖后下推服务端 SQL（清单不在本地 filter，本地切片就是假分页）
  const [search, setSearch] = useState('');
  // 标签候选来自服务端「可见域 tags 并集」：分页后前端只持有当前页，就地求并集会漏标签且随翻页抖动
  const [tagOptions, setTagOptions] = useState<string[]>([]);
  // 导出要完整图表载荷（sql_query/semantic_query/data_cache 不在分页清单的瘦行里）：按需拉当前看板详情
  const [exportSource, setExportSource] = useState<DashboardModel | null>(null);
  const [nameDialog, setNameDialog] = useState<{ id?: number; name: string } | null>(null);
  const [settingsId, setSettingsId] = useState<number | null>(null);
  const [visibleRolesId, setVisibleRolesId] = useState<number | null>(null);
  const [deleteId, setDeleteId] = useState<number | null>(null);
  const [templates, setTemplates] = useState(false);
  const [busy, setBusy] = useState(false);
  const lock = useRef(false);
  const appliedSearch = useRef('');
  const filters = store.listFilters;
  const ws = workspaceId ? Number(workspaceId) : 0;
  // 离开看板页即终止未完成的图表查询，避免连接被占导致其他功能一直 pending
  useCancelChartRefreshOnLeave();
  // 进页 / 切工作空间：服务端真分页取第 1 页，筛选一并重置（停在旧页码 + 新范围会拿到错位的空清单）
  useEffect(() => {
    setSearch(''); appliedSearch.current = '';
    void store.loadDashboardPage({ workspaceId: ws, page: 1, filters: {} });
  }, [workspaceId]);
  useEffect(() => {
    // 取 store 方法走 getState：把整个 store 放进依赖数组会每次状态变更都重跑（拉标签→set→重跑→死循环）
    useDashboardStore.getState().loadDashboardTags(ws)
      .then(setTagOptions)
      // 拉不到标签候选 = 标签筛选这条入口失效，必须说出来（不静默留个空下拉）
      .catch(() => { setTagOptions([]); toast.error(tr('k_pd01a7f3c1')); });
  }, [ws]);
  // 搜索防抖下推（停手 300ms 再请求），且改关键词一律回到第 1 页
  useEffect(() => {
    const term = search.trim();
    if (term === appliedSearch.current) return;
    appliedSearch.current = term;
    const timer = setTimeout(() => void store.loadDashboardPage({
      page: 1, filters: { ...useDashboardStore.getState().listFilters, search: term },
    }), 300);
    return () => clearTimeout(timer);
  }, [search]);
  /** 改筛选即回第 1 页并重新请求（分页条的 total 用服务端返回值，不自算） */
  const applyFilters = (patch: DashboardListFilters) => void store.loadDashboardPage({
    page: 1, filters: { ...store.listFilters, ...patch },
  });
  useEffect(() => {
    const id = store.currentId;
    if (!id) { setExportSource(null); return; }
    let alive = true;
    client.get(`/dashboard/${id}`)
      .then(({ data }) => { if (alive) setExportSource(normalizeDashboard(data)); })
      .catch(() => {
        if (!alive) return;
        setExportSource(null);
        toast.error(tr('k_pd02b8e4d2'));
      });
    return () => { alive = false; };
  }, [store.currentId]);
  // 已用标签 = 服务端可见域并集（业务可读名，无裸 id），排序仍按中文本地序
  const allTags = useMemo(() => [...tagOptions].sort((a, b) => a.localeCompare(b, 'zh')), [tagOptions]);
  const settings = store.dashboards.find(d => d.id === settingsId);
  const run = async (action: () => Promise<unknown>) => {
    if (lock.current) return;
    lock.current = true; setBusy(true);
    // 透出服务端错因(如「仅看板属主或管理员可修改」), 不把权限拒绝吞成笼统失败
    try { await action(); } catch (e: any) { toast.error(e?.response?.data?.detail || e?.message || tr('k_915593a1d4')); }
    finally { lock.current = false; setBusy(false); }
  };
  // 可写性由服务端裁决(editable): 角色授予的可见权不含编辑权, 无编辑权不渲染写入口
  const canEdit = (d: DashboardModel) => d.editable === true;
  // 首/尾判定跨页看（分页后当前页首行未必是整份清单的首行）；服务端仍是越界的最终裁决
  const totalPages = Math.max(1, Math.ceil(store.listTotal / Math.max(1, store.listPageSize)));
  const isListFirst = (id: number) => store.listPage <= 1 && store.dashboards[0]?.id === id;
  const isListLast = (id: number) => store.listPage >= totalPages && store.dashboards[store.dashboards.length - 1]?.id === id;
  // 可见角色配置是平台级授权面(接口仅 admin), 不随看板属主开放
  const isAdmin = useAuthStore(s => s.user?.role === 'admin');
  const edit = (id: number) => navigate(`/dashboard/editor/${id}`, { state: { from: location.pathname } });
  // 卡片上的「播放」= 单看板大屏展示; 看板管理页的「轮播」入口已按需求移除
  // (组轮播仍在工作空间「数据看板」的组合卡上, 进大屏后间隔由播放菜单即时选)
  const play = (id: number) => navigate(`/screen/${id}?group=0&from=${encodeURIComponent(location.pathname)}`, { state: { from: location.pathname } });
  // 上移/下移由服务端在同口径排序里定位相邻行交换 sort_order（分页后前端不持有整份清单，
  // 旧「整表重排回传全量 sort_order」不可用）；越界/置顶区被拒时服务端回可读原因。
  const move = (id: number, direction: -1 | 1) => run(async () => {
    const res = await store.moveDashboard(id, direction);
    if (!res.moved && res.message) toast.error(res.message);
  });
  return <div className="flex h-full min-h-0 flex-col bg-background">
    {/* 顶部（标题/操作 + Tab + 过滤栏 + 标签芯片）全部留在滚动口之外：翻列表时页头不再被卷走，也不再占大片空白。 */}
    <Tabs defaultValue="boards" className="flex min-h-0 flex-1 flex-col">
      <header className="shrink-0 border-b bg-background px-5 py-2.5 md:px-8 flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <h1 className="text-lg font-semibold leading-tight tracking-tight">{t("k_2c0ab88554")}</h1>
          <p className="text-xs text-muted-foreground">{t("k_923bf74378")}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" onClick={() => setTemplates(true)}>{t("k_70ed3af18f")}</Button>
          <DashboardExportImport dashboard={exportSource} onImport={async data => { await store.createFromTemplate(data); }} />
          <Button size="sm" disabled={busy} onClick={() => setNameDialog({ name: '' })}><Plus className="mr-2 h-4 w-4" />{t("k_1f4018dc56")}</Button>
        </div>
      </header>
      <div className="shrink-0 px-5 md:px-8 pt-3">
        <TabsList>
          <TabsTrigger value="boards">{t("k_b28fbb99a5")}</TabsTrigger>
          <TabsTrigger value="groups">{t("k_da398d5bd4")}</TabsTrigger>
        </TabsList>
      </div>
      <TabsContent value="boards" className="mt-0 flex min-h-0 flex-1 flex-col">
      <div className="shrink-0 flex flex-wrap items-center gap-3 px-5 md:px-8 py-3">
        <div className="relative min-w-[200px] flex-1 max-w-md"><Search className="absolute left-3 top-3 h-4 w-4 text-muted-foreground" /><Input aria-label={t("k_523c4abfeb")} placeholder={t("k_127bb80888")} className="pl-9" value={search} onChange={e => setSearch(e.target.value)} /></div>
        <select aria-label={t("k_f0b2137cbd")} className="h-10 rounded-md border bg-background px-3 text-sm" value={filters.status || 'all'} onChange={e => applyFilters({ status: e.target.value })}><option value="all">{t("k_1a4c26d92d")}</option>{Object.entries(DASHBOARD_STATUS_MAP).map(([key, value]) => <option key={key} value={key}>{value.label}</option>)}</select>
        {/* 标签筛选：独立下拉框（与状态框同规格、同处筛选栏）；选项 = 可见域标签并集，单选命中即显示 */}
        <select aria-label={t("k_4c5844e33d")} className="h-10 rounded-md border bg-background px-3 text-sm" disabled={allTags.length === 0}
          value={filters.tags?.[0] || 'all'} onChange={e => applyFilters({ tags: e.target.value === 'all' ? [] : [e.target.value] })}>
          <option value="all">{allTags.length === 0 ? tr('k_c0a19ca7ac') : tr('k_ffd92f5524')}</option>
          {allTags.map(t => <option key={t} value={t}>{t}</option>)}
        </select>
        {/* 选中态走 lib/toggleState 那一份口径：旧写法只把 variant 换成 secondary，而亮色主题下
            --secondary 近乎白底，落在卡片上看不出有没有选中。这里除底色/文字/字重/ring 外，
            再给 aria-pressed（语义）与实心星形（图标）两层线索，不靠单一色相传达状态。 */}
        <Button variant="ghost" aria-pressed={!!filters.favoritesOnly} className={filters.favoritesOnly ? TOGGLE_ACTIVE_CLASS : ''} onClick={() => applyFilters({ favoritesOnly: !filters.favoritesOnly })}><Star className={`mr-2 h-4 w-4 ${filters.favoritesOnly ? 'fill-current' : ''}`} />{t("k_70a5ae0f89")}</Button>
        {/* 计数用服务端过滤后的 total（当前页长度充数就是假分页） */}
        <span className="ml-auto text-xs text-muted-foreground">{store.listTotal} {tr('k_2adc5b9af2')}</span>
      </div>
      {/* 仅此区滚动。relative 不是装饰：卡片内绝对定位后代若祖先链无定位元素，会以 ICB 为包含块
          越过裁剪把文档撑高，滚轮便把整个系统页面卷走；滚动口自身作包含块才会被裁在这里。 */}
      <div className="relative flex-1 min-h-0 overflow-auto px-5 md:px-8 pb-5 md:pb-8 space-y-4">
      {library.error && <div role="alert" className="text-sm text-muted-foreground">{t("k_d7507f81bc")}<Button variant="link" onClick={library.refresh}>{t("k_e2d53a6d3a")}</Button></div>}
      {store.error && <div role="alert">{store.error}<Button variant="link" onClick={() => store.reloadList()}>{t("k_e2d53a6d3a")}</Button></div>}
      {store.loading && !store.dashboards.length ? <p>{t("k_5ff053b763")}</p> : !store.dashboards.length ?
        <div className="rounded-xl border border-dashed py-24 text-center"><LayoutDashboard className="mx-auto mb-4 h-10 w-10 text-muted-foreground" /><p className="font-medium">{store.listTotal ? tr('k_72f9535253') : tr('k_38ab45c46b')}</p><p className="mt-2 text-sm text-muted-foreground">{t("k_f5c2fc20b1")}</p></div> :
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5">
          {store.dashboards.map(db => <article key={db.id} className="group flex h-full flex-col overflow-hidden rounded-xl border bg-card transition-shadow hover:shadow-md">
            <button type="button" aria-label={tr('k_06447f54c9', { p0: db.name })} className="block w-full border-b" onClick={() => navigate(`/system/dashboards/${db.id}`)}>
              {/* 预览槽固定高度（与工作区数据看板同一口径）：长画布的看板不得把卡片撑高一屏 */}
              <DashboardThumbnailFrame dashboard={db}><DashboardThumbnail dashboard={db} items={library.items} /></DashboardThumbnailFrame>
            </button>
            <div className="flex flex-1 flex-col gap-1.5 px-3 py-2">
              <div className="flex items-start gap-2"><div className="min-w-0 flex-1"><h2 className="truncate text-sm font-semibold" title={db.name}>{db.name}</h2><p className="mt-0.5 truncate text-xs text-muted-foreground">{db.description || tr('k_8c3ec9dfd5')}</p></div>
                <button aria-label={`${store.favorites.includes(db.id) ? tr('k_f22cec2866') : tr('k_ae336cd047')} ${db.name}`} className="p-1" onClick={() => { store.toggleFavorite(db.id); if (filters.favoritesOnly) void store.reloadList(); }}><Star className={`h-4 w-4 ${store.favorites.includes(db.id) ? 'fill-current' : 'text-muted-foreground'}`} /></button>
                <DropdownMenu><DropdownMenuTrigger asChild><Button aria-label={tr('k_1aa146b002', { p0: db.name })} size="icon" variant="ghost" className="h-6 w-6"><MoreHorizontal className="h-4 w-4" /></Button></DropdownMenuTrigger><DropdownMenuContent align="end">
                  {canEdit(db) && <DropdownMenuItem disabled={busy} onClick={() => setNameDialog({ id: db.id, name: db.name })}><Edit className="mr-2 h-4 w-4" />{t("k_1cd80fd7a8")}</DropdownMenuItem>}
                  <DropdownMenuItem disabled={busy} onClick={() => run(() => store.copyDashboard(db.id))}><Copy className="mr-2 h-4 w-4" />{t("k_c818d130ef")}</DropdownMenuItem>
                  {canEdit(db) && <DropdownMenuItem disabled={busy} onClick={() => run(() => store.setDefault(db.id))}><Star className="mr-2 h-4 w-4" />{t("k_536a009a9b")}</DropdownMenuItem>}
                  {canEdit(db) && <DropdownMenuItem onClick={() => setSettingsId(db.id)}><Settings className="mr-2 h-4 w-4" />{t("k_274fe542c9")}</DropdownMenuItem>}
                  {canEdit(db) && isAdmin && <DropdownMenuItem onClick={() => setVisibleRolesId(db.id)}><Users className="mr-2 h-4 w-4" />{t("k_292665dc6b")}</DropdownMenuItem>}
                  {/* 固化必须用当前主题的**精确**包：主题包被禁用/下架时宁可置灰，
                      也不能把兜底的 tp_datafoundry 物化进看板（静默换皮） */}
                  {canEdit(db) && <DropdownMenuItem disabled={busy || !themePackExact(theme, library.items)} onClick={() => run(async () => {
                    const packComp = themePackExact(theme, library.items);
                    if (packComp) await store.updateDashboard(db.id, { filters: applyScreenComponent(db.filters, packComp) } as any);
                  })}><Star className="mr-2 h-4 w-4" />{tr('k_9aee42d2ca')}{theme})</DropdownMenuItem>}
                  <DropdownMenuItem onClick={() => store.setCurrent(db.id)}>{t("k_c8b927550f")}</DropdownMenuItem>
                  {canEdit(db) && <DropdownMenuSeparator />}
                  {canEdit(db) && <DropdownMenuItem disabled={busy || isListFirst(db.id)} onClick={() => move(db.id, -1)}><ArrowUp className="mr-2 h-4 w-4" />{t("k_8a0c839791")}</DropdownMenuItem>}
                  {canEdit(db) && <DropdownMenuItem disabled={busy || isListLast(db.id)} onClick={() => move(db.id, 1)}><ArrowDown className="mr-2 h-4 w-4" />{t("k_05c46fa3b7")}</DropdownMenuItem>}
                  {canEdit(db) && <DropdownMenuSeparator />}{canEdit(db) && <DropdownMenuItem disabled={busy} className="text-destructive" onClick={() => setDeleteId(db.id)}><Trash2 className="mr-2 h-4 w-4" />{t("k_3755f56f2f")}</DropdownMenuItem>}
                  {!canEdit(db) && <DropdownMenuItem disabled><Users className="mr-2 h-4 w-4" />{t("k_8b7f4548d1")}</DropdownMenuItem>}
                </DropdownMenuContent></DropdownMenu>
              </div>
              {/* 徽标与更新时间合成一行（与 DashboardCatalogCards 的 ROW_CLS 同口径）：卡片不再上下偏厚 */}
              <div className="flex min-h-5 items-center gap-2 overflow-hidden text-xs"><Badge variant="secondary" className="shrink-0">{DASHBOARD_STATUS_MAP[db.status || 'designing']?.label || tr('k_27dd25e68c')}</Badge>{db.is_default && <Badge variant="outline" className="shrink-0">{t("k_c8d09cf955")}</Badge>}<span className="shrink-0 self-center text-muted-foreground">{db.charts.filter(c => !c.chart_type.startsWith('widget_')).length} {tr('k_00f3d03679')}</span><span aria-hidden className="shrink-0 text-muted-foreground/60">·</span><span className="min-w-0 truncate text-muted-foreground" title={tr('k_d8b63a4010', { p0: db.updated_at ? new Date(db.updated_at).toLocaleString('zh-CN') : '—' })}>{tr('k_3a6d9cd555')}{' '}{db.updated_at ? new Date(db.updated_at).toLocaleString('zh-CN') : '—'}</span></div>
              {/* 标签行（有标签才渲染）：同类看板靠标签一眼区分；最多展示 4 个，余下 +N */}
              {db.tags && db.tags.length > 0 && (
                <div className="flex flex-wrap gap-1 text-[11px]">
                  {db.tags.slice(0, 4).map(t => <span key={t} title={tr('k_967a7eee6f', { p0: t })} className="max-w-[110px] truncate rounded bg-muted px-1.5 py-0.5 text-muted-foreground">#{t}</span>)}
                  {db.tags.length > 4 && <span className="text-muted-foreground">+{db.tags.length - 4}</span>}
                </div>
              )}
              {/* 行几何与「数据看板」的共享卡片同一口径（见 DashboardCatalogCards）：
                  预览槽固定高 + 操作条 mt-auto 贴底，描述长短/标签有无不得把按钮顶来顶去 */}
              <div className="mt-auto flex gap-2 border-t pt-2">{canEdit(db) ? <Button size="sm" className="flex-1" onClick={() => edit(db.id)}><Edit className="mr-1 h-3.5 w-3.5" />{t("k_a7f814c0a4")}</Button> : <Button size="sm" variant="outline" className="flex-1" onClick={() => navigate(`/system/dashboards/${db.id}`)}><Eye className="mr-1 h-3.5 w-3.5" />{t("k_f7acefd2d4")}</Button>}<Button size="sm" variant="outline" onClick={() => navigate(`/system/dashboards/${db.id}`)}><Eye className="mr-1 h-3.5 w-3.5" />{t("k_de61aa8e1c")}</Button><Button size="sm" variant="ghost" disabled={db.status !== 'enabled'} title={t("k_13911685e2")} aria-label={t("k_21925350de")} onClick={() => play(db.id)}><Play className="h-4 w-4" /></Button></div>
            </div>
          </article>)}
        </div>}
      </div>
      {/* 分页条放在滚动口之外（PaginationBar 契约的 flex 尾栏）：total 用服务端 COUNT，
          翻页/换档位带 page/page_size 重新请求，不在本地对全量二次切片 */}
      <PaginationBar
        page={store.listPage}
        pageSize={store.listPageSize}
        total={store.listTotal}
        busy={store.loading || busy}
        onChange={page => void store.loadDashboardPage({ page })}
        onPageSizeChange={pageSize => void store.loadDashboardPage({ page: 1, pageSize })}
      />
        </TabsContent>
        <TabsContent value="groups" className="mt-0 min-h-0 flex-1 overflow-auto px-5 md:px-8 py-4">
          <DashboardGroupsAdmin />
        </TabsContent>
      </Tabs>
    <Dialog open={!!nameDialog} onOpenChange={open => { if (!open && !busy) setNameDialog(null); }}><DialogContent><DialogHeader><DialogTitle>{nameDialog?.id ? tr('k_8cca6731d2') : tr('k_1f4018dc56')}</DialogTitle><DialogDescription>{tr('k_84b05a86cb')}</DialogDescription></DialogHeader><Input autoFocus aria-label={t("k_2bfc55aef9")} placeholder={t("k_9bebfe670e")} value={nameDialog?.name || ''} onChange={e => setNameDialog(d => d && ({ ...d, name: e.target.value }))} /><DialogFooter><Button disabled={busy || !nameDialog?.name.trim()} onClick={() => run(async () => {
      if (!nameDialog) return;
      if (nameDialog.id) { await store.updateDashboard(nameDialog.id, { name: nameDialog.name.trim() }); setNameDialog(null); }
      else { const id = await store.createDashboard(nameDialog.name.trim(), workspaceId ? Number(workspaceId) : undefined); setNameDialog(null); edit(id); }
    })}>{busy ? tr('k_6644f06197') : tr('k_e83a256e4f')}</Button></DialogFooter></DialogContent></Dialog>
    <Dialog open={deleteId !== null} onOpenChange={open => { if (!open && !busy) setDeleteId(null); }}><DialogContent><DialogHeader><DialogTitle>{t("k_346806cc8d")}</DialogTitle><DialogDescription>{t("k_5eba1e1f5a")}</DialogDescription></DialogHeader><DialogFooter><Button variant="outline" disabled={busy} onClick={() => setDeleteId(null)}>{t("k_4d0b4688c7")}</Button><Button variant="destructive" disabled={busy} onClick={() => run(async () => { if (deleteId !== null) await store.deleteDashboard(deleteId); setDeleteId(null); })}>{t("k_3c06abe116")}</Button></DialogFooter></DialogContent></Dialog>
    <Dialog open={!!settings} onOpenChange={open => { if (!open) setSettingsId(null); }}><DialogContent className="max-w-2xl max-h-[90vh] overflow-auto"><DialogHeader><DialogTitle>{t("k_274fe542c9")}</DialogTitle></DialogHeader>{settings && <DashboardSettings key={settings.id} dashboard={settings} allTags={allTags} onClose={() => setSettingsId(null)} />}</DialogContent></Dialog>
    <Dialog open={visibleRolesId !== null} onOpenChange={open => { if (!open) setVisibleRolesId(null); }}><DialogContent className="max-w-lg max-h-[85vh] overflow-auto"><DialogHeader><DialogTitle>{t("k_292665dc6b")}</DialogTitle><DialogDescription>{tr('k_93c3044e84')}</DialogDescription></DialogHeader>{visibleRolesId !== null && <DashboardVisibleRoles key={visibleRolesId} dashboardId={visibleRolesId} onClose={() => setVisibleRolesId(null)} />}</DialogContent></Dialog>
    <DashboardTemplates open={templates} onClose={() => setTemplates(false)} items={library.items} onApply={async template => { const id = await store.createFromTemplate(template); setTemplates(false); edit(id); }} />
  </div>;
}

/** 看板可见角色配置：勾选可查看该看板的角色（授权表双向同一份数据） */
function DashboardVisibleRoles({ dashboardId, onClose }: { dashboardId: number; onClose: () => void }) {
  const [roles, setRoles] = useState<Array<{ id: number; name: string; display_name: string }>>([]);
  const [selected, setSelected] = useState<number[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const lock = useRef(false);

  useEffect(() => {
    let alive = true;
    (async () => {
      setLoading(true);
      try {
        const [{ data: roleData }, { data: visData }] = await Promise.all([
          client.get('/roles/'),
          client.get(`/dashboard/${dashboardId}/visible-roles`),
        ]);
        if (!alive) return;
        setRoles(Array.isArray(roleData) ? roleData : []);
        setSelected(Array.isArray(visData) ? visData.map((r: any) => r.role_id) : []);
      } catch {
        if (alive) toast.error(tr('k_d60d5409d5'));
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => { alive = false; };
  }, [dashboardId]);

  const toggle = (roleId: number) => {
    setSelected(prev => prev.includes(roleId) ? prev.filter(id => id !== roleId) : [...prev, roleId]);
  };

  const save = async () => {
    if (lock.current) return;
    lock.current = true; setSaving(true);
    try {
      await client.put(`/dashboard/${dashboardId}/visible-roles`, { role_ids: selected });
      toast.success(tr('k_ed982e06f7'));
      onClose();
    } catch {
      toast.error(tr('k_6de920b4e4'));
    } finally {
      lock.current = false; setSaving(false);
    }
  };

  return <div className="space-y-4">
    {loading ? <p className="text-sm text-muted-foreground">{t("k_300ee3dee4")}</p> : roles.length === 0 ? (
      <p className="text-sm text-muted-foreground text-center py-4">{t("k_6103376362")}</p>
    ) : (
      <div className="space-y-1 max-h-[320px] overflow-auto">
        {roles.map(role => (
          <div key={role.id} className="flex items-center justify-between border rounded px-3 py-2">
            <div className="flex items-center gap-2 min-w-0">
              <span className="text-sm font-medium truncate">{role.display_name}</span>
              <code className="text-xs bg-muted px-1.5 py-0.5 rounded flex-shrink-0">{role.name}</code>
            </div>
            <Switch checked={selected.includes(role.id)} onCheckedChange={() => toggle(role.id)} />
          </div>
        ))}
      </div>
    )}
    <p className="text-xs text-muted-foreground">{t("k_248306af24")}</p>
    <Button disabled={loading || saving} onClick={save}>{saving ? tr('k_6644f06197') : tr('k_fadf24dbc5')}</Button>
  </div>;
}

function DashboardSettings({ dashboard, allTags, onClose }: { dashboard: DashboardModel; allTags: string[]; onClose: () => void }) {
  const updateDashboard = useDashboardStore(s => s.updateDashboard);
  const [status, setStatus] = useState<DashboardStatus>(dashboard.status || 'designing');
  const [params, setParams] = useState<DashboardParam[]>(() => structuredClone(dashboard.params || []));
  const [pageParams, setPageParams] = useState<PageParam[]>(() => structuredClone(dashboard.page_params || []));
  const [filterBar, setFilterBar] = useState<FilterBarConfig>(() => filterBarConfigOf(dashboard.filters));
  const [tags, setTags] = useState<string[]>(() => (dashboard.tags ? [...dashboard.tags] : []));
  const [tagDraft, setTagDraft] = useState('');
  const [saving, setSaving] = useState(false);
  const lock = useRef(false);
  // 标签自由录入：trim + 去空 + 去重（与后端归一口径一致，避免前端写了后端又改掉的错位）
  const addTag = () => {
    const t = tagDraft.trim();
    if (!t) return;
    setTags(prev => prev.includes(t) ? prev : [...prev, t]);
    setTagDraft('');
  };
  // 已有标签：同样吃服务端并集（分页后当前页只是全量的一小截，就地求并集会缺标签选项）
  const existingTags = allTags;
  const toggleTag = (t: string) => setTags(prev => prev.includes(t) ? prev.filter(x => x !== t) : [...prev, t]);
  const save = async () => {
    if (lock.current) return;
    const valid = (items: { name: string }[]) => items.every(p => /^[A-Za-z_][\w]*$/.test(p.name)) && new Set(items.map(p => p.name)).size === items.length;
    if (!valid(params) || !valid(pageParams)) { toast.error(tr('k_80aabfea3c')); return; }
    lock.current = true; setSaving(true);
    // 轮播间隔设置项随看板管理页的轮播入口一并移除：该值已无消费方（大屏页的间隔在播放菜单里即时选），
    // 留着就是“能填但不起作用”的死输入口；carousel_interval 字段本身仍在库/接口里，不写即保持原值。
    try { await updateDashboard(dashboard.id, { status, params, page_params: pageParams, filters: { ...dashboard.filters, filterBar }, tags }); toast.success(tr('k_669e3a20e8')); onClose(); }
    catch { toast.error(tr('k_15ce5a022b')); } finally { lock.current = false; setSaving(false); }
  };
  return <div className="space-y-5"><p className="text-xs text-muted-foreground">{t("k_5461571ecc")}</p>
    <div className="flex flex-wrap gap-2">{Object.entries(DASHBOARD_STATUS_MAP).map(([key, value]) => <Button key={key} variant={status === key ? 'default' : 'outline'} disabled={saving} onClick={() => setStatus(key as DashboardStatus)}>{value.label}</Button>)}</div>
    {/* 标签：自由文本分类，保存后进管理页「已用标签」芯片可过滤（不参与取数/权限） */}
    <div className="space-y-2">
      <Label className="text-sm font-medium">{t("k_ae0a7afece")}</Label>
      <div className="flex gap-2">
        <Input aria-label={t("k_4a9223d889")} placeholder={t("k_98f0acdf20")} value={tagDraft}
          onChange={e => setTagDraft(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); addTag(); } }} />
        <Button type="button" variant="outline" disabled={saving || !tagDraft.trim()} onClick={addTag}>{t("k_94191ce210")}</Button>
      </div>
      {/* 已有标签：点选即加入（已在当前看板的显选中态，再点取消）；新标签用上方输入框 */}
      {existingTags.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted-foreground shrink-0">{t("k_7e1ca0bbd8")}</span>
          {existingTags.map(t => {
            const on = tags.includes(t);
            return (
              <button key={t} type="button" aria-pressed={on} disabled={saving} onClick={() => toggleTag(t)}
                title={on ? tr('k_219986f46a', { p0: t }) : tr('k_d0156f3f67', { p0: t })}
                className={`rounded-full border px-2 py-0.5 text-xs transition-colors ${on ? TOGGLE_ACTIVE_CLASS : 'hover:bg-muted'}`}>
                #{t}
              </button>
            );
          })}
        </div>
      )}
      {tags.length > 0 ? (
        <div className="flex flex-wrap gap-1.5">
          {tags.map(t => (
            <span key={t} className="inline-flex items-center gap-1 rounded-full bg-muted px-2 py-0.5 text-xs">
              #{t}
              <button type="button" aria-label={tr('k_b409ff9925', { p0: t })} disabled={saving} className="text-muted-foreground hover:text-foreground" onClick={() => setTags(prev => prev.filter(x => x !== t))}>×</button>
            </span>
          ))}
        </div>
      ) : <p className="text-xs text-muted-foreground">{t("k_08e4211e7a")}</p>}
    </div>
    <DashboardParamsManager params={params} pageParams={pageParams} charts={dashboard.charts || []}
      onChange={next => { setParams(next.params); setPageParams(next.page_params); }}
      filterBar={filterBar} onFilterBarChange={setFilterBar} />
    <Button disabled={saving} onClick={save}>{saving ? tr('k_6644f06197') : tr('k_4323be7239')}</Button>
  </div>;
}
