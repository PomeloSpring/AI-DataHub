import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { RefreshCw, Clock, MoreHorizontal, Save } from 'lucide-react';
import { DropdownMenu, DropdownMenuContent, DropdownMenuTrigger, DropdownMenuLabel, DropdownMenuSeparator } from '@/components/ui/dropdown-menu';
import { Button } from '@/components/ui/button';
import { toast } from '@/lib/toast';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import client from '@/api/client';
import { useDashboardStore } from '@/stores/dashboardStore';

export interface DashboardRefreshConfig {
  dashboard_id: number;
  schedule_type: 'disabled' | 'interval' | 'cron';
  interval_seconds: number | null;
  cron_expression: string | null;
  timezone: string;
  cache_ttl_seconds: number;
  is_active: boolean;
  version: number;
  last_run_at: string | null;
  last_status: string | null;
  run_count: number;
}

interface DashboardRefreshRun {
  run_id: number;
  status: 'queued' | 'running' | 'success' | 'partial' | 'failed' | 'timeout' | 'cancelled' | 'cache_hit';
  cache_hit?: boolean;
  result_summary?: string | null;
  error_message?: string | null;
}

// 进入失效自动刷新的回包：未失效 / 未启用自动刷新时不建实例，run_id 为空
interface StaleRefreshResult {
  run_id: number | null;
  status: DashboardRefreshRun['status'] | 'not_configured';
  cache_hit?: boolean;
  deduplicated?: boolean;
  reason?: string;
}

interface DashboardAutoRefreshProps {
  dashboardId: number;
  refreshManageable: boolean;
  /** 手动整板刷新入口：由角色权限码 `dashboard:manage` 裁决（调用方传 hasPerm 结果，不看角色名）。 */
  canManualRefresh?: boolean;
  config?: DashboardRefreshConfig;
  cacheStale?: boolean;
  loading?: boolean;
  onCompleted?: () => void | Promise<void>;
  menuItems?: ReactNode;
}

const REFRESH_INTERVALS = [
  { value: 30, labelKey: 'interval30s' },
  { value: 60, labelKey: 'interval1m' },
  { value: 300, labelKey: 'interval5m' },
  { value: 600, labelKey: 'interval10m' },
  { value: 1800, labelKey: 'interval30m' },
  { value: 3600, labelKey: 'interval1h' },
  { value: 86400, labelKey: 'interval1d' },
  { value: 604800, labelKey: 'interval7d' },
  { value: 2592000, labelKey: 'interval30d' },
] as const;

const TERMINAL = new Set(['success', 'partial', 'failed', 'timeout', 'cancelled', 'cache_hit']);

// 缓存有效期的输入单位。落库与接口口径始终是秒（cache_ttl_seconds），单位只是输入便利，
// 换算集中在一处，避免「界面写天、库里存秒」两套口径各自漂移。
const CACHE_TTL_UNITS = [
  { value: 'second', seconds: 1, labelKey: 'unitSecond' },
  { value: 'minute', seconds: 60, labelKey: 'unitMinute' },
  { value: 'hour', seconds: 3600, labelKey: 'unitHour' },
  { value: 'day', seconds: 86400, labelKey: 'unitDay' },
] as const;
type CacheTtlUnit = (typeof CACHE_TTL_UNITS)[number]['value'];

// 与后端 dashboard_refresh_service.MIN_CACHE_TTL / MAX_CACHE_TTL 同值：只作输入框上下限提示，
// 真正的裁决仍在服务端（越界会显式报错，不做静默截断）。
const MIN_CACHE_TTL_SECONDS = 30;
const MAX_CACHE_TTL_SECONDS = 15552000; // 180 天，与后端 MAX_CACHE_TTL 同值

/** 秒 → 「数量 + 单位」：取能整除的最大单位，别让用户对着 5184000 秒这种数字估时长 */
function splitCacheTtl(seconds: number): { amount: number; unit: CacheTtlUnit } {
  const total = Number.isFinite(seconds) && seconds > 0 ? Math.round(seconds) : 60;
  const unit = [...CACHE_TTL_UNITS].reverse().find(u => total % u.seconds === 0) ?? CACHE_TTL_UNITS[0];
  return { amount: total / unit.seconds, unit: unit.value };
}

export default function DashboardAutoRefresh({
  dashboardId, refreshManageable, canManualRefresh = false, config, cacheStale, loading, onCompleted, menuItems,
}: DashboardAutoRefreshProps) {
  const { t } = useTranslation(['dashboard']);
  const [scheduleType, setScheduleType] = useState<'disabled' | 'interval' | 'cron'>(config?.schedule_type || 'disabled');
  const [intervalSeconds, setIntervalSeconds] = useState<number>(config?.interval_seconds || 60);
  const [cronExpression, setCronExpression] = useState(config?.cron_expression || '*/5 * * * *');
  const initialCacheTtl = splitCacheTtl(config?.cache_ttl_seconds || 60);
  const [cacheTtlAmount, setCacheTtlAmount] = useState<number>(initialCacheTtl.amount);
  const [cacheTtlUnit, setCacheTtlUnit] = useState<CacheTtlUnit>(initialCacheTtl.unit);
  const [enabled, setEnabled] = useState<boolean>(!!config?.is_active);
  const [busy, setBusy] = useState(false);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const mounted = useRef(true);
  const pollToken = useRef(0);
  // 进入看板时缓存已失效 → 主动刷新一次；按看板 id 去重，不循环重发
  const autoRefreshTried = useRef<number | null>(null);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; pollToken.current += 1; };
  }, []);

  useEffect(() => {
    setScheduleType(config?.schedule_type || 'disabled');
    setIntervalSeconds(config?.interval_seconds || 60);
    setCronExpression(config?.cron_expression || '*/5 * * * *');
    const nextCacheTtl = splitCacheTtl(config?.cache_ttl_seconds || 60);
    setCacheTtlAmount(nextCacheTtl.amount);
    setCacheTtlUnit(nextCacheTtl.unit);
    setEnabled(!!config?.is_active);
  }, [config]);

  const pollRun = useCallback(async (runId: number, mode: 'manual' | 'auto' = 'manual') => {
    const token = ++pollToken.current;
    // 渐进式进度：整板任务逐图写缓存，已完成的图先落到实时覆盖层，
    // 不必等 run 终态才重载载荷（否则 24 图要 40~60 秒内图面一动不动）
    let since = '';
    // 逐图进度拉取失败不能静默：静默吞错会让“图面不逐个更新”看起来像没做
    // （2026-12-07 真实事故：端点 500 被 catch 吞掉，用户只看到“还是一起蹦出来”）。
    // 每个 run 只提示一次，带上可诊断原因；整板刷新的结论仍以 run 状态为准。
    let progressiveBroken = false;
    const pullFinished = async () => {
      try {
        const { data } = await client.get<{ charts: Array<{ id: number; data_cache: string | null; data_cache_at: string | null }> }>(
          `/dashboard/${dashboardId}/refresh-runs/${runId}/charts`, { params: since ? { since } : undefined });
        if (!mounted.current || token !== pollToken.current) return;
        const finished = data?.charts || [];
        if (!finished.length) return;
        useDashboardStore.getState().applyBoardRefreshCharts(dashboardId, finished);
        const times = finished.map(c => c.data_cache_at).filter((t): t is string => !!t);
        if (times.length) since = times.reduce((a, b) => (a > b ? a : b));
      } catch (error: any) {
        if (!mounted.current || token !== pollToken.current) return;
        const reason = error?.response?.status ? `HTTP ${error.response.status}` : String(error?.message || error);
        console.warn('[DashboardAutoRefresh] 逐图进度拉取失败', error);
        if (progressiveBroken) return;
        progressiveBroken = true;
        toast.error(t('autoRefresh.progressiveFailed', { reason }));
      }
    };
    while (mounted.current && token === pollToken.current) {
      const { data } = await client.get<DashboardRefreshRun>(`/dashboard/${dashboardId}/refresh-runs/${runId}`);
      if (!mounted.current || token !== pollToken.current) return;
      if (TERMINAL.has(data.status)) {
        const ok = data.status === 'success' || data.status === 'partial';
        setFailed(!ok);
        if (data.status === 'cache_hit') toast.success(t('autoRefresh.cacheHit'));
        else if (data.status === 'success') toast.success(mode === 'auto' ? t('autoRefresh.autoRefreshed') : t('autoRefresh.refreshSuccess'));
        else if (data.status === 'partial') toast.error(data.result_summary || t('autoRefresh.partialFailed'));
        else toast.error(data.result_summary || data.error_message || t('autoRefresh.failedToast'));
        // 没有宿主回调时（非看板页面嵌入）至少把最后一批已完成图拉下来，不丢最后几秒的结果
        if (!onCompleted) await pullFinished();
        if (ok && onCompleted) await onCompleted();
        return;
      }
      await pullFinished();
      await new Promise(resolve => window.setTimeout(resolve, 1000));
    }
  }, [dashboardId, onCompleted, t]);

  const refresh = useCallback(async () => {
    if (busy || loading) return;
    setBusy(true); setFailed(false);
    // 整板任务在服务端跑：图面必须同步显示"在刷新"，否则用户盯着静止的图表不知道点了有没有生效
    // （置位与任务同起同落，终态/失败/组件卸载都在 finally 里清除，不留常转的假状态）
    useDashboardStore.getState().setBoardRefreshing(dashboardId, true);
    try {
      const { data } = await client.post<DashboardRefreshRun>(`/dashboard/${dashboardId}/refresh`);
      if (data.cache_hit || data.status === 'cache_hit') {
        toast.success(t('autoRefresh.cacheHit'));
        return;
      }
      await pollRun(data.run_id);
    } catch (error: any) {
      if (mounted.current) {
        setFailed(true);
        toast.error(error?.response?.data?.detail || t('autoRefresh.failedToast'));
      }
    } finally {
      useDashboardStore.getState().setBoardRefreshing(dashboardId, false);
      if (mounted.current) setBusy(false);
    }
  }, [busy, dashboardId, loading, pollRun, t]);

  // 进入看板发现缓存失效 → 触发一次整板刷新。系统能力：看得见这块板就生效，
  // 不要求看板管理权限（手动刷取数据才要 `dashboard:manage`）。
  // 轮询与手动路径**同源**（`pollRun`）：同样拉逐图进度落到覆盖层，图面随取随到；
  // 只轮状态会让查看者退化成“整板跑完才一起更新”（2026-12-11 回归）。
  const autoRefresh = useCallback(async () => {
    if (busy || loading) return;
    setBusy(true); setFailed(false);
    useDashboardStore.getState().setBoardRefreshing(dashboardId, true);
    try {
      const { data } = await client.post<StaleRefreshResult>(
        `/dashboard/${dashboardId}/refresh-if-stale`);
      // 未失效 / 未启用自动刷新：不派发也不提示（每次进入都弹提示就是噪音）
      if (!data?.run_id || data.status === 'cache_hit' || data.status === 'not_configured') return;
      await pollRun(data.run_id, 'auto');
    } catch (error: any) {
      if (!mounted.current) return;
      setFailed(true);
      const reason = error?.response?.data?.detail
        || (error?.response?.status ? `HTTP ${error.response.status}` : String(error?.message || error));
      // 缓存已失效却刷不了，用户必须知道为什么（no-silent-degradation）
      toast.error(t('autoRefresh.autoFailed', { reason }));
    } finally {
      useDashboardStore.getState().setBoardRefreshing(dashboardId, false);
      if (mounted.current) setBusy(false);
    }
  }, [busy, dashboardId, loading, pollRun, t]);

  // 进入看板时缓存已失效 → 主动发起一次整板刷新（系统能力，不要求管理权限）。
  // 旧口径：失效了仍直接展示旧数据，用户看到的是「数据不更新」（2026-12-11 用户拍板）。
  // 一次进入只触发一次；失败显式提示，不在这里循环重发。
  useEffect(() => {
    if (!cacheStale || loading || busy) return;
    if (autoRefreshTried.current === dashboardId) return;
    autoRefreshTried.current = dashboardId;
    void autoRefresh();
  }, [autoRefresh, busy, cacheStale, dashboardId, loading]);

  // 单位换算只在这一处发生（接口口径始终是秒）；非数字一律落 0，让服务端按越界显式报错，
  // 不把 NaN 序列化成 null —— 那会触发服务端「沿用旧值」的静默回退。
  const cacheTtlUnitSeconds = (CACHE_TTL_UNITS.find(u => u.value === cacheTtlUnit) ?? CACHE_TTL_UNITS[0]).seconds;
  const cacheTtlSeconds = Number.isFinite(cacheTtlAmount) ? Math.round(cacheTtlAmount * cacheTtlUnitSeconds) : 0;

  const save = async () => {
    setSaving(true);
    try {
      const payload = scheduleType === 'interval'
        ? { schedule_type: scheduleType, interval_seconds: intervalSeconds, cache_ttl_seconds: cacheTtlSeconds, timezone: 'Asia/Shanghai' }
        : scheduleType === 'cron'
          ? { schedule_type: scheduleType, cron_expression: cronExpression, cache_ttl_seconds: cacheTtlSeconds, timezone: 'Asia/Shanghai' }
          : { schedule_type: 'disabled', cache_ttl_seconds: cacheTtlSeconds, timezone: 'Asia/Shanghai' };
      const { data } = await client.put<DashboardRefreshConfig>(`/dashboard/${dashboardId}/refresh-config`, payload);
      setEnabled(data.is_active);
      setScheduleType(data.schedule_type);
      setIntervalSeconds(data.interval_seconds || 60);
      setCronExpression(data.cron_expression || '*/5 * * * *');
      const savedCacheTtl = splitCacheTtl(data.cache_ttl_seconds);
      setCacheTtlAmount(savedCacheTtl.amount);
      setCacheTtlUnit(savedCacheTtl.unit);
      toast.success(t('autoRefresh.saved'));
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('autoRefresh.saveFailed'));
    } finally {
      if (mounted.current) setSaving(false);
    }
  };

  const toggle = async () => {
    setSaving(true);
    try {
      const { data } = await client.patch<DashboardRefreshConfig>(`/dashboard/${dashboardId}/refresh-config`, { is_active: !enabled });
      setEnabled(data.is_active);
      toast.success(data.is_active ? t('autoRefresh.resumed') : t('autoRefresh.paused'));
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('autoRefresh.saveFailed'));
    } finally {
      if (mounted.current) setSaving(false);
    }
  };

  return <div className="flex shrink-0 items-center gap-1" data-testid="dashboard-refresh-actions">
    {canManualRefresh && <Tooltip><TooltipTrigger asChild>
      <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={failed ? t('autoRefresh.retryAria') : t('autoRefresh.refreshAria')} disabled={busy || loading} onClick={() => void refresh()}>
        <RefreshCw className={`h-4 w-4 ${busy || loading ? 'animate-spin' : ''} ${failed ? 'text-destructive' : ''}`} />
      </Button>
    </TooltipTrigger><TooltipContent>{failed ? t('autoRefresh.retryAria') : t('autoRefresh.refreshAria')}</TooltipContent></Tooltip>}
    <DropdownMenu><DropdownMenuTrigger asChild>
      <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={t('autoRefresh.moreAria')} title={t('autoRefresh.moreAria')}>
        <Clock className={`hidden h-4 w-4 sm:block ${refreshManageable && enabled ? 'text-primary' : ''}`} /><MoreHorizontal className="h-4 w-4 sm:hidden" />
      </Button>
    </DropdownMenuTrigger><DropdownMenuContent align="end" className={refreshManageable ? 'w-72' : 'w-56'}>
      {refreshManageable && <>
      <DropdownMenuLabel>{t('autoRefresh.label')}</DropdownMenuLabel>
      <div className="space-y-3 px-2 py-2">
        <label className="block text-xs">
          {t('autoRefresh.intervalAria')}
          <select aria-label={t('autoRefresh.intervalAria')} className="mt-1 w-full rounded border bg-background p-2 text-sm"
            value={scheduleType} onChange={e => setScheduleType(e.target.value as typeof scheduleType)}>
            <option value="disabled">{t('autoRefresh.offOption')}</option>
            <option value="interval">{t('autoRefresh.fixedInterval')}</option>
            <option value="cron">{t('autoRefresh.customCron')}</option>
          </select>
        </label>
        {scheduleType === 'interval' && <label className="block text-xs">
          {t('autoRefresh.fixedInterval')}
          <select aria-label={t('autoRefresh.fixedIntervalAria')} className="mt-1 w-full rounded border bg-background p-2 text-sm"
            value={intervalSeconds} onChange={e => setIntervalSeconds(Number(e.target.value))}>
            {REFRESH_INTERVALS.map(item => <option key={item.value} value={item.value}>{t('autoRefresh.every', { interval: t(`autoRefresh.${item.labelKey}` as 'autoRefresh.intervalOff') })}</option>)}
          </select>
        </label>}
        {scheduleType === 'cron' && <label className="block text-xs">
          Cron
          <input className="mt-1 w-full rounded border bg-background p-2 font-mono text-sm" value={cronExpression}
            onChange={e => setCronExpression(e.target.value)} placeholder={t('autoRefresh.cronPlaceholder')} />
        </label>}
        <div className="text-xs">
          {t('autoRefresh.cacheTtl')}
          <div className="mt-1 flex items-center gap-2">
            <input type="number" step="any" min={MIN_CACHE_TTL_SECONDS / cacheTtlUnitSeconds} max={MAX_CACHE_TTL_SECONDS / cacheTtlUnitSeconds}
              aria-label={t('autoRefresh.cacheTtl')} className="min-w-0 flex-1 rounded border bg-background p-2 text-sm"
              value={cacheTtlAmount} onChange={e => { const next = Number(e.target.value); setCacheTtlAmount(Number.isFinite(next) ? next : 0); }} />
            <select aria-label={t('autoRefresh.cacheTtlUnitAria')} className="shrink-0 rounded border bg-background p-2 text-sm"
              value={cacheTtlUnit} onChange={e => setCacheTtlUnit(e.target.value as CacheTtlUnit)}>
              {CACHE_TTL_UNITS.map(u => <option key={u.value} value={u.value}>{t(`autoRefresh.${u.labelKey}` as 'autoRefresh.unitSecond')}</option>)}
            </select>
          </div>
          {/* 落库口径是秒：换算结果必须看得见，否则用户无法核对「2 天」到底存成了多少秒 */}
          {cacheTtlUnit !== 'second' && <p className="mt-1 text-muted-foreground">{t('autoRefresh.cacheTtlSecondsHint', { seconds: cacheTtlSeconds })}</p>}
        </div>
        <div className="flex items-center gap-2">
          <Button size="sm" className="flex-1" disabled={saving} onClick={() => void save()}><Save className="mr-2 h-4 w-4" />{t('autoRefresh.save')}</Button>
          {scheduleType !== 'disabled' && <Button size="sm" variant="outline" disabled={saving} onClick={() => void toggle()}>{enabled ? t('autoRefresh.pause') : t('autoRefresh.resume')}</Button>}
        </div>
      </div>
      <p className="px-2 py-2 text-xs text-muted-foreground">
        {config?.last_run_at ? t('autoRefresh.lastSuccess', { time: new Date(config.last_run_at).toLocaleString() }) : t('autoRefresh.never')}
      </p>
      </>}
      {menuItems && <><DropdownMenuSeparator />{menuItems}</>}
    </DropdownMenuContent></DropdownMenu>
  </div>;
}
