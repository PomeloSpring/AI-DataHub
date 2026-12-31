import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Navigate, useLocation, useNavigate, useParams } from 'react-router-dom';
import { ArrowLeft, Edit, Maximize, Minimize, SlidersHorizontal } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ResponsiveDashboardCanvas } from '@/components/DashboardCanvas';
import { DashboardRuntimeParams } from '@/components/DashboardParams';
import { editableParamRows, uncontrolledParams } from '@/lib/dashboardParamAssembly';
import { useAuthStore } from '@/stores/authStore';
import { useHasPerm } from '@/stores/permissionStore';
import { useDashboardStore } from '@/stores/dashboardStore';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import { useCancelChartRefreshOnLeave } from '@/hooks/useCancelChartRefreshOnLeave';
import { isEditingTarget } from '@/lib/dashboardDesign';
import { cn } from '@/lib/utils';
import { transitionClass } from '@/lib/motion';
import { boardMotionRef, useMotion } from '@/hooks/useMotion';
import DashboardAutoRefresh from '@/components/DashboardAutoRefresh';
import { DropdownMenu, DropdownMenuContent, DropdownMenuTrigger, DropdownMenuItem } from '@/components/ui/dropdown-menu';
import { useDashboardFullscreen } from '@/hooks/useDashboardFullscreen';
import { fetchVisibleGroups, type GroupView } from '@/lib/dashboardCatalog';
import client from '@/api/client';
import { useTranslation } from 'react-i18next';
import { t as tr } from '@/i18n/runtime';

// 大屏播放范围 = 仪表盘组(组内 ∩ 角色可见 enabled); group=0/缺省(管理域入口)=全部可见 enabled。
// 兼容旧链接的 workspace_id 参数(语义迁移为组)。
function playbackScope(searchText: string, state: { from?: string } | null) {
  const search = new URLSearchParams(searchText);
  const origin = search.get('from') || state?.from;
  const returnPath = typeof origin === 'string' && /^\/(?:ws|dashboards|system)\//.test(origin) && !origin.includes('\\') ? origin : '/dashboards';
  const sourceScope = returnPath.match(/^\/dashboards\/(\d+)/)?.[1];
  const raw = search.get('group') ?? search.get('workspace_id') ?? sourceScope;
  return { returnPath, scope: raw === undefined ? undefined : Number(raw), sourceScope };
}
export default function Screen() {
  const { t } = useTranslation('ui');
  const location = useLocation();
  const { scope, returnPath, sourceScope } = playbackScope(location.search, location.state);
  if (scope === undefined && !returnPath.startsWith('/system/')) return <Navigate to="/dashboards" replace />;
  if ((scope !== undefined && (!Number.isSafeInteger(scope) || scope < 0)) || (sourceScope && Number(sourceScope) !== scope)) return <div role="alert" className="p-8">{t("k_05f3db8b1c")}<a href="/dashboards" className="underline">{t("k_dd1816330b")}</a></div>;
  return <ScreenPlayer key={scope ?? 0} />;
}
function ScreenPlayer() {
  const { t, i18n } = useTranslation(['ui', 'dashboard']);
  const { dashboardId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  // 退出大屏时回到用户进入前的页面；默认回数据看板。
  const context = playbackScope(location.search, location.state);
  const { returnPath } = context;
  const scope = context.scope ?? 0;
  // 从组域/工作空间内嵌页"播放"进入时保持只读（不开放"编辑外观与数据"入口）。
  const fromWorkspace = !returnPath.startsWith('/system/');
  const user = useAuthStore(s => s.user);
  // 整板刷新（手动/配置）归 `dashboard:manage` 权限码：谁能刷由角色配置决定，不看角色名。
  const canRefreshBoard = useHasPerm('dashboard:manage');
  const library = useVisLibrary();
  const [groups, setGroups] = useState<GroupView[]>([]);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const { fullscreen, toggleFullscreen } = useDashboardFullscreen(root);
  const [visible, setVisible] = useState(true);
  const [paused, setPaused] = useState(false);
  const [interval, setIntervalValue] = useState(() => {
    const value = Number(new URLSearchParams(location.search).get('interval'));
    return Number.isSafeInteger(value) && value >= 3 && value <= 3600 ? value : 0;
  });
  const timer = useRef<ReturnType<typeof setTimeout>>();
  // 播放范围 = 当前仪表盘组内可见 enabled(scope>0); 管理域 = 全部可见 enabled
  const enabled = useMemo(() => {
    const rows = scope > 0
      ? (groups.find(g => g.id === scope)?.dashboards || [])
      : groups.flatMap(g => g.dashboards);
    return rows.filter(d => d.status === 'enabled');
  }, [groups, scope]);
  const currentMeta = ready ? enabled.find(d => d.id === Number(dashboardId)) : undefined;
  // 完整看板(含 charts/params)按需加载
  const [detail, setDetail] = useState<any>(null);
  const reloadDetail = useCallback(async (id: number) => {
    const { data } = await client.get(`/dashboard/${id}`);
    setDetail(data);
    useDashboardStore.getState().adoptDashboard(data);
  }, []);
  const currentIdRef = useRef<number | undefined>(undefined);
  currentIdRef.current = detail?.id;
  // 切换语言：重拉看板详情（带新 Accept-Language）并刷新组目录名；失败显式置 error 提供重试，不静默展示旧语言。
  useEffect(() => {
    const onLanguageChanged = () => {
      setRetry(r => r + 1);
      const id = currentIdRef.current;
      if (id) void reloadDetail(id).catch(() => setError(tr('k_0da4300f53')));
    };
    i18n.on('languageChanged', onLanguageChanged);
    return () => { i18n.off('languageChanged', onLanguageChanged); };
  }, [i18n, reloadDetail]);
  const [detailLoading, setDetailLoading] = useState(false);
  // 切板转场：板上挂载的动效预设 > 个人偏好 > 默认档（默认 transition=none，硬切如旧）
  const { motion, cssVars: motionCss, reason: motionReason } = useMotion({ board: boardMotionRef(detail?.filters) });
  const transition = transitionClass(motion.transition);
  // 转场不短于轮播间隔时下一块板会打断转场 —— 显式提醒，不静默截断（护栏：不做降级掩盖）
  const transitionClash = interval > 0 && motion.transition.effect !== 'none'
    && motion.transition.durationMs >= interval * 1000;
  // 退出大屏播放即终止未完成的图表查询，避免连接被占导致其他功能一直 pending
  useCancelChartRefreshOnLeave();
  useEffect(() => {
    if (!currentMeta?.id) { setDetail(null); return; }
    let cancelled = false;
    setDetailLoading(true);
    setDetail(null);
    client.get(`/dashboard/${currentMeta.id}`)
      .then(({ data }) => {
        if (cancelled) return;
        setDetail(data);
        // 登记当前看板：参数栏、查询/导出控件与图表重查询都以 store 上下文为唯一通道
        useDashboardStore.getState().adoptDashboard(data);
      })
      .catch(() => { if (!cancelled) setError(tr('k_0da4300f53')); })
      .finally(() => { if (!cancelled) setDetailLoading(false); });
    return () => { cancelled = true; };
  }, [currentMeta?.id]);
  useEffect(() => {
    let cancelled = false; setReady(false); setError('');
    fetchVisibleGroups()
      .then(gs => { if (!cancelled) { setGroups(gs); setReady(true); } })
      .catch(() => { if (!cancelled) { setError(tr('k_4c205276c7')); setReady(true); } });
    return () => { cancelled = true; };
  }, [retry]);
  const index = enabled.findIndex(d => d.id === currentMeta?.id);
  const go = useCallback((delta: number) => {
    if (!enabled.length) return;
    navigate(`/screen/${enabled[(index + delta + enabled.length) % enabled.length].id}${location.search}`, { replace: true, state: location.state });
  }, [enabled.map(d => d.id).join(','), index, navigate, location.state, location.search]);
  useEffect(() => {
    if (!currentMeta || !interval || paused || enabled.length < 2) return;
    const id = window.setInterval(() => go(1), interval * 1000);
    return () => window.clearInterval(id);
  }, [currentMeta?.id, interval, paused, go]);
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.defaultPrevented || isEditingTarget(e.target) || document.querySelector('[role="dialog"],[role="menu"]')) return;
      if (e.key === 'Escape' && !document.fullscreenElement) navigate(returnPath);
      if (e.key.toLowerCase() === 'f' && !e.ctrlKey && !e.metaKey) { e.preventDefault(); void toggleFullscreen(); }
      if (e.key === 'ArrowRight') go(1);
      if (e.key === 'ArrowLeft') go(-1);
    };
    window.addEventListener('keydown', key); return () => window.removeEventListener('keydown', key);
  }, [go, toggleFullscreen, navigate, returnPath]);
  const showControls = () => { setVisible(true); clearTimeout(timer.current); timer.current = setTimeout(() => setVisible(false), 5000); };
  useEffect(() => { showControls(); return () => clearTimeout(timer.current); }, []);
  // 无 board id 直接进大屏：从清单首块板起播（组内 = 管理端编排首位，与「数据看板」点组合卡同一口径）
  if (!dashboardId && ready && !error && enabled.length) return <Navigate to={`/screen/${enabled[0].id}${location.search}`} replace state={location.state} />;
  if (!currentMeta || !detail || error) return <div className="p-8 text-center"><p role="status">{detailLoading || !ready ? tr('k_37dc7bfce2') : error || tr('k_e78bf30184')}</p>{error && <Button variant="outline" onClick={() => setRetry(v => v + 1)}>{t("k_e2d53a6d3a")}</Button>}<Button variant="link" onClick={() => navigate(returnPath)}>{t("k_8d2906babb")}</Button></div>;
  const canManageRefresh = !!detail.refresh_manageable || canRefreshBoard;
  return <div ref={root} className="fixed inset-0 z-40 flex flex-col overflow-hidden bg-background" onMouseMove={showControls} onTouchStart={showControls}>
    <header className={`z-10 flex h-12 shrink-0 items-center gap-1 border-b bg-background/95 px-3 ${fullscreen ? `absolute inset-x-0 top-0 transition-opacity ${visible ? '' : 'opacity-0 focus-within:opacity-100 hover:opacity-100'}` : ''}`}>
      <Button size="sm" variant="ghost" onClick={() => navigate(returnPath)}><ArrowLeft className="h-4 w-4" /><span className="sr-only">{t("k_4acd359b51")}</span></Button>
      <h1 className="min-w-0 flex-1 truncate font-semibold">{detail.name}</h1>
      <DashboardAutoRefresh key={detail.id} dashboardId={detail.id} refreshManageable={canManageRefresh}
        canManualRefresh={canRefreshBoard}
        config={detail.refresh_config} cacheStale={!!detail.cache_stale} loading={detailLoading}
        onCompleted={() => reloadDetail(detail.id)} menuItems={<>
        <div className="space-y-2 p-2">
          <label className="block text-xs">{t("k_48293dd531")}<select aria-label={t("k_48293dd531")} className="mt-1 w-full rounded border bg-background p-2" value={detail.id} onChange={e => navigate(`/screen/${e.target.value}${location.search}`, { replace: true, state: location.state })}>{enabled.map(d => <option key={d.id} value={d.id}>{d.name}</option>)}</select></label>
          <label className="block text-xs">{t("k_629780a2f8")}<select aria-label={t("k_629780a2f8")} className="mt-1 w-full rounded border bg-background p-2" value={interval} onChange={e => setIntervalValue(Number(e.target.value))}>{[...new Set([0, 5, 10, 15, 30, 60, 120, 300, interval])].sort((a, b) => a - b).map(v => <option key={v} value={v}>{v ? tr('k_551efa4fd5', { p0: v }) : tr('k_5ecd36af5a')}</option>)}</select></label>
        </div>
        <DropdownMenuItem onClick={() => setPaused(v => !v)}>{paused ? tr('k_36f0bdaef1') : tr('k_8f1cce00c7')}</DropdownMenuItem>
        {enabled.length > 1 && <><DropdownMenuItem onClick={() => go(-1)}>{t("k_2215cee2a6")}</DropdownMenuItem><DropdownMenuItem onClick={() => go(1)}>{t("k_6dc0e11df5")}</DropdownMenuItem></>}
      </>} />
      {/* 入口存在与否 = 面板里真的能改东西（与 DashboardRuntimeParams 同判据）：
          只看 uncontrolledParams 全量的话，只剩只读常数的看板会渲出一个点开是空的按钮 */}
      {!!editableParamRows(uncontrolledParams(detail, detail.charts || [])).length && <DropdownMenu><DropdownMenuTrigger asChild><Button size="icon" variant="ghost" title={t("k_e9d5ab4d74")} aria-label={t("k_e9d5ab4d74")}><SlidersHorizontal className="h-4 w-4" /></Button></DropdownMenuTrigger><DropdownMenuContent align="end" className="w-80"><DashboardRuntimeParams dashboard={detail} container="dropdown" /></DropdownMenuContent></DropdownMenu>}
      <Button size="icon" variant="ghost" title={t("k_93c44f6b1b")} aria-label={t("k_f989477f06")} onClick={toggleFullscreen}>{fullscreen ? <Minimize className="h-4 w-4" /> : <Maximize className="h-4 w-4" />}</Button>
      {!fromWorkspace && (user?.role === 'admin' || user?.id === detail.owner_id) && <Button size="icon" variant="ghost" aria-label={t("k_61d5fcf98e")} title={t("k_61d5fcf98e")} onClick={() => navigate(`/dashboard/editor/${detail.id}`, { state: { from: location.pathname + location.search } })}><Edit className="h-4 w-4" /></Button>}
    </header>
    {library.error && <div role="alert" className="px-4 text-xs">{library.error}<Button variant="link" onClick={library.refresh}>{t("k_e2d53a6d3a")}</Button></div>}
    {/* 动效预设失效（下架/禁用/系统减少动效）要说在明处：不能让用户以为"挂了没反应" */}
    {motionReason && <p role="status" className="px-4 py-1 text-xs text-muted-foreground">{motionReason}</p>}
    {/* 大屏播放走与阅读页同一套响应式页面网格：按视口宽度铺满、超出部分纵向滚动。
        旧做法是把像素画布 contain-fit 进一屏：高看板被高度卡住缩放比，整块只占屏宽一半多，
        字模与坐标轴标签跟着缩到不可读（用户反馈“大屏播放限制了页面的一半区域”）。
        断点不写死：由容器实际宽度分档（≥1920 落大屏 64 列，否则桌面/平板），拼接屏与笔记本预览各自适配。 */}
    {transitionClash && <p role="alert" className="px-4 py-1 text-xs text-amber-600 dark:text-amber-400">
      {tr('k_de2b6fd62b')}{' '}{motion.transition.durationMs}{tr('k_9cfcf18019')}{' '}{interval}{tr('k_acec9dd09c')}</p>}
    {/* key 挂在被动画的容器上：换一块板 = 该层重挂载一次，转场才会重播；
        数据刷新/参数变更不会重挂载，因此也不会重播（入场只属于"出现"这一刻） */}
    <div key={detail.id} className={cn('relative min-h-0 flex-1 overflow-y-auto overflow-x-hidden', transition)} style={motionCss}>
      <ResponsiveDashboardCanvas dashboard={detail} items={library.items} />
    </div>
  </div>;
}
