/**
 * 任务监控 — 系统配置「运维管理」下的统一任务监控台
 *
 * 三个页签：
 * 1. 定时任务：系统内置任务（可暂停不可移除）+ 用户创建的定时任务（可停止/移除）；
 * 2. 队列任务：定时执行 / 报告生成 / 同步执行 三类队列执行实例（进度、结果、卡死标记、停止）；
 * 3. 同步任务：数据同步任务定义 + 本体知识库同步水位线。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { toast } from '@/lib/toast';
import PaginationBar, { DEFAULT_PAGE_SIZE } from '@/components/PaginationBar';
import { t , t as tr } from '@/i18n/runtime';
import {
  Activity, RefreshCw, Play, Square, Trash2, Pause, ListChecks, Timer,
  AlertTriangle, XCircle, Clock, Database, Search,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select';
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import {
  fetchMonitorSummary, listMonitoredTasks, stopMonitoredTask, removeMonitoredTask,
  pauseSystemJob, listQueuedRuns, stopQueuedRun, cleanupStaleRuns,
  listMonitoredSyncTasks, toggleMonitoredSyncTask, stopMonitoredSyncTask,
  removeMonitoredSyncTask, listKbSyncState, toggleDashboardRefresh, triggerDashboardRefresh, stopDashboardRefresh,
  type MonitorSummary, type MonitoredTask, type QueuedRun, type SyncTaskRow, type KbSyncRow,
} from '@/api/taskMonitor';
import { dagApi, type DagRun } from '@/api/dag';
import { useTranslation } from 'react-i18next';

const STATUS_MAP: Record<string, { label: string; className: string }> = {
  queued: { label: t('k_e5ac1d2029'), className: 'bg-blue-500/10 text-blue-500 border-blue-500/20' },
  running: { label: t('k_5942497005'), className: 'bg-blue-500/10 text-blue-500 border-blue-500/20' },
  success: { label: t('k_51991a5d11'), className: 'bg-green-500/10 text-green-500 border-green-500/20' },
  partial: { label: t('k_2f2b7e05e3'), className: 'bg-yellow-500/10 text-yellow-500 border-yellow-500/20' },
  failed: { label: t('k_3e3c8068bb'), className: 'bg-red-500/10 text-red-500 border-red-500/20' },
  timeout: { label: t('k_ff06c243d7'), className: 'bg-yellow-500/10 text-yellow-500 border-yellow-500/20' },
  cancelled: { label: t('k_a5ffdc95ee'), className: 'bg-gray-500/10 text-gray-500 border-gray-500/20' },
  paused: { label: t('k_a2d930fd03'), className: 'bg-gray-500/10 text-gray-500 border-gray-500/20' },
};

const RUN_KIND_LABEL: Record<string, string> = {
  scheduled: t('k_225dd64c40'), report: t('k_8be9be9eb2'), sync: t('k_6579270bad'),
  dashboard_refresh: t('k_dashboard_refresh_kind'),
};

/**
 * 任务类型显示口径（与「任务类型」筛选选项同源，避免两套判据漂移）：
 * 内置任务与看板刷新任务按 kind 区分，用户定时任务按 task_type（agent / query）。
 * 历史缺陷：只判 task_type，看板刷新任务（task_type='dashboard_refresh'）落进 else
 * 分支被显示成「查询任务」，用户按显示理解就以为「看板刷新任务」筛不出来。
 */
function taskTypeLabel(task: { kind: string; task_type: string }): string {
  if (task.kind === 'system_job') return t('k_dcc1aa5622');
  if (task.kind === 'dashboard_refresh') return t('k_dashboard_refresh_tasks');
  return task.task_type === 'agent' ? t('k_b96475af63') : t('k_d44ea70a73');
}

function StatusBadge({ status }: { status: string | null }) {
  const { t } = useTranslation('ui');
  const conf = STATUS_MAP[status || ''] || { label: status || t('k_1622dc9b6b'), className: 'bg-muted text-muted-foreground' };
  return <Badge variant="outline" className={conf.className}>{conf.label}</Badge>;
}

function fmtTime(value: string | null | undefined): string {
  return value ? String(value).replace('T', ' ').slice(0, 19) : '—';
}

function fmtElapsed(run: QueuedRun): string {
  if (run.elapsed_ms) return `${(run.elapsed_ms / 1000).toFixed(1)}s`;
  return '—';
}

function runProgress(run: QueuedRun): string {
  if (run.kind === 'scheduled') {
    const done = (run.done_count ?? 0) + (run.fail_count ?? 0);
    return run.total_count ? tr('k_2d0c716605', { p0: done, p1: run.total_count }) : '—';
  }
  if (run.kind === 'report') {
    return run.raw_status === 'queued' ? tr('k_e5ac1d2029') : run.raw_status === 'running' ? tr('k_1ae3a9842b') : '—';
  }
  if (run.kind === 'dashboard_refresh') {
    const done = (run.done_count ?? 0) + (run.fail_count ?? 0);
    return run.total_count ? tr('k_2d0c716605', { p0: done, p1: run.total_count }) : '—';
  }
  return tr('k_a112f7aa24', { p0: run.rows_read ?? 0, p1: run.rows_written ?? 0 });
}

/**
 * 关键词搜索框：停手 delay 后才提交到服务端（防抖），提交时回到第 1 页。
 * 首次挂载/回写（input === committed）不启动定时器，避免翻页被“弹回”第 1 页。
 */
function useKeywordFilter(resetPage: () => void, delay = 300) {
  const [input, setInput] = useState('');
  const [committed, setCommitted] = useState('');
  const resetRef = useRef(resetPage);
  resetRef.current = resetPage;
  useEffect(() => {
    if (input === committed) return;
    const timer = setTimeout(() => { setCommitted(input); resetRef.current(); }, delay);
    return () => clearTimeout(timer);
  }, [input, committed, delay]);
  const clear = useCallback(() => { setInput(''); setCommitted(''); resetRef.current(); }, []);
  return { input, setInput, committed, clear };
}

function StatCard({ icon: Icon, label, value, accent, warn }: {
  icon: any; label: string; value: number; accent?: string; warn?: boolean;
}) {
  return (
    <Card>
      <CardContent className="p-4 flex items-center gap-3">
        <div className={`h-10 w-10 rounded-lg flex items-center justify-center ${accent || 'bg-primary/10'}`}>
          <Icon className={`h-5 w-5 ${warn && value > 0 ? 'text-destructive' : 'text-primary'}`} />
        </div>
        <div>
          <div className={`text-2xl font-bold leading-tight ${warn && value > 0 ? 'text-destructive' : ''}`}>{value}</div>
          <div className="text-xs text-muted-foreground">{label}</div>
        </div>
      </CardContent>
    </Card>
  );
}

/** 详情弹窗内的最近执行历史：点一行打开该次执行的完整详情 */
function RunHistoryTable({ runs, loading, onOpenRun }: {
  runs: QueuedRun[]; loading: boolean; onOpenRun: (run: QueuedRun) => void;
}) {
  const { t } = useTranslation('ui');
  return (
    <div className="border rounded-lg overflow-hidden">
      <table className="w-full text-sm">
        <thead className="bg-muted/50">
          <tr>
            <th className="text-left p-2 font-medium">{t("k_e8868af6eb")}</th>
            <th className="text-left p-2 font-medium">{t("k_62e951a692")}</th>
            <th className="text-left p-2 font-medium">{t("k_acf014bff8")}</th>
            <th className="text-left p-2 font-medium">{t("k_a9704e1997")}</th>
            <th className="text-left p-2 font-medium">{t("k_0a2c91cec6")}</th>
          </tr>
        </thead>
        <tbody>
          {loading ? (
            <tr><td colSpan={5} className="p-4 text-center text-muted-foreground">{t('k_26b5bd4947')}</td></tr>
          ) : runs.length === 0 ? (
            <tr><td colSpan={5} className="p-4 text-center text-muted-foreground">{t("k_71ad137eca")}</td></tr>
          ) : runs.map(run => (
            <tr key={`${run.kind}-${run.run_id}`}
                className="border-t hover:bg-muted/30 cursor-pointer"
                onClick={() => onOpenRun(run)}>
              <td className="p-2">{fmtTime(run.started_at)}</td>
              <td className="p-2">
                <div className="flex items-center gap-1">
                  <StatusBadge status={run.normalized_status} />
                  {run.stuck && (
                    <Badge variant="outline" className="bg-red-500/10 text-red-500 border-red-500/20">{t("k_5a55e67093")}</Badge>
                  )}
                </div>
              </td>
              <td className="p-2">{runProgress(run)}</td>
              <td className="p-2">{fmtElapsed(run)}</td>
              <td className="p-2 max-w-[220px]">
                <div className="truncate text-muted-foreground" title={run.result_summary || run.error_hint || ''}>
                  {run.result_summary || run.error_hint || '—'}
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function TaskMonitor() {
  const { t } = useTranslation('ui');
  const [summary, setSummary] = useState<MonitorSummary | null>(null);
  const [tasks, setTasks] = useState<MonitoredTask[]>([]);
  const [tasksTotal, setTasksTotal] = useState(0);
  const [taskSource, setTaskSource] = useState<'all' | 'system' | 'user'>('all');
  const [taskStatus, setTaskStatus] = useState<'all' | 'enabled' | 'disabled' | 'stuck'>('all');
  const [taskType, setTaskType] = useState<'all' | 'system_job' | 'dashboard_refresh' | 'query' | 'agent'>('all');
  const [taskPage, setTaskPage] = useState(1);
  const taskKeyword = useKeywordFilter(() => setTaskPage(1));
  const [runs, setRuns] = useState<QueuedRun[]>([]);
  const [runsTotal, setRunsTotal] = useState(0);
  const [runKind, setRunKind] = useState<'all' | 'scheduled' | 'report' | 'sync' | 'dashboard_refresh'>('all');
  const [runStatus, setRunStatus] = useState('active');
  const [runPage, setRunPage] = useState(1);
  const runKeyword = useKeywordFilter(() => setRunPage(1));
  const [syncTasks, setSyncTasks] = useState<SyncTaskRow[]>([]);
  const [syncTotal, setSyncTotal] = useState(0);
  const [syncStatus, setSyncStatus] = useState<'all' | 'active' | 'inactive' | 'running'>('all');
  const [syncMode, setSyncMode] = useState<'all' | 'full' | 'incremental'>('all');
  const [syncPage, setSyncPage] = useState(1);
  const syncKeyword = useKeywordFilter(() => setSyncPage(1));
  const [kbRows, setKbRows] = useState<KbSyncRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [autoRefresh, setAutoRefresh] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<MonitoredTask | SyncTaskRow | null>(null);
  const [removeKind, setRemoveKind] = useState<'task' | 'sync'>('task');
  const [detailRun, setDetailRun] = useState<QueuedRun | null>(null);
  const [detailTask, setDetailTask] = useState<MonitoredTask | null>(null);
  const [detailSync, setDetailSync] = useState<SyncTaskRow | null>(null);
  const [taskRuns, setTaskRuns] = useState<QueuedRun[]>([]);
  const [taskRunsLoading, setTaskRunsLoading] = useState(false);
  const [dagRuns, setDagRuns] = useState<DagRun[]>([]);
  const navigate = useNavigate();
  const [PAGE_SIZE, setPageSize] = useState(DEFAULT_PAGE_SIZE);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [sum, taskRes, runRes, syncRes, kbRes] = await Promise.all([
        fetchMonitorSummary(),
        listMonitoredTasks({
          source: taskSource === 'all' ? undefined : taskSource,
          status: taskStatus === 'all' ? undefined : taskStatus,
          task_type: taskType === 'all' ? undefined : taskType,
          keyword: taskKeyword.committed.trim() || undefined,
          page: taskPage, page_size: PAGE_SIZE,
        }),
        listQueuedRuns({
          kind: runKind === 'all' ? undefined : runKind,
          status: runStatus === 'all' ? undefined : runStatus,
          keyword: runKeyword.committed.trim() || undefined,
          page: runPage, size: PAGE_SIZE,
        }),
        listMonitoredSyncTasks({
          keyword: syncKeyword.committed.trim() || undefined,
          status: syncStatus === 'all' ? undefined : syncStatus,
          sync_mode: syncMode === 'all' ? undefined : syncMode,
          page: syncPage, page_size: PAGE_SIZE,
        }),
        listKbSyncState(),
      ]);
      setSummary(sum);
      setTasks(taskRes.items);
      setTasksTotal(taskRes.total);
      setRuns(runRes.items);
      setRunsTotal(runRes.total);
      setSyncTasks(syncRes.items);
      setSyncTotal(syncRes.total);
      setKbRows(kbRes.items);
      // 删改后当前页可能被删空：收敛到上一个有效页重取，不停在空白页
      if (taskRes.items.length === 0 && taskPage > 1) setTaskPage(taskPage - 1);
      if (runRes.items.length === 0 && runPage > 1) setRunPage(runPage - 1);
      if (syncRes.items.length === 0 && syncPage > 1) setSyncPage(syncPage - 1);
      dagApi.listRuns({ page: 1, size: 10 })
        .then(({ data }) => setDagRuns(data.items || []))
        .catch(() => setDagRuns([]));
    } catch (error: any) {
      toast.error(tr('k_957b81d9b8', { p0: error?.response?.data?.detail || error?.message || tr('k_10821483f0') }));
    } finally {
      setLoading(false);
    }
  }, [taskSource, taskStatus, taskType, taskKeyword.committed, taskPage,
      runKind, runStatus, runKeyword.committed, runPage,
      syncStatus, syncMode, syncKeyword.committed, syncPage, PAGE_SIZE]);

  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    if (!autoRefresh) return;
    const timer = setInterval(load, 30000);
    return () => clearInterval(timer);
  }, [autoRefresh, load]);

  // ── 任务详情（点开行查看，含最近执行历史）──────────────────────────

  const openTaskDetail = (task: MonitoredTask) => {
    setDetailTask(task);
    setDetailSync(null);
    setTaskRuns([]);
    if (task.kind === 'system_job') return;
    setTaskRunsLoading(true);
    listQueuedRuns({ kind: task.kind === 'dashboard_refresh' ? 'dashboard_refresh' : 'scheduled', task_id: Number(task.task_id), page: 1, size: 5 })
      .then(res => setTaskRuns(res.items))
      .catch((error: any) => toast.error(tr('k_6e59714ddf', { p0: error?.response?.data?.detail || error?.message || tr('k_10821483f0') })))
      .finally(() => setTaskRunsLoading(false));
  };

  const openSyncDetail = (task: SyncTaskRow) => {
    setDetailSync(task);
    setDetailTask(null);
    setTaskRuns([]);
    setTaskRunsLoading(true);
    listQueuedRuns({ kind: 'sync', task_id: task.id, page: 1, size: 5 })
      .then(res => setTaskRuns(res.items))
      .catch((error: any) => toast.error(tr('k_6e59714ddf', { p0: error?.response?.data?.detail || error?.message || tr('k_10821483f0') })))
      .finally(() => setTaskRunsLoading(false));
  };

  // ── Actions ────────────────────────────────────────────────────

  const handlePauseJob = async (task: MonitoredTask, paused: boolean) => {
    try {
      await pauseSystemJob(String(task.task_id), paused);
      toast.success(paused ? t('k_598817edea') : t('k_b14b435a51'));
      load();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('k_5fa802bef5'));
    }
  };

  const handleTriggerDashboard = async (task: MonitoredTask) => {
    try {
      const res = await triggerDashboardRefresh(Number(task.task_id));
      toast.success(res.cache_hit ? t('k_dashboard_refresh_cache_hit') : t('k_dashboard_refresh_triggered'));
      load();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('k_5fa802bf5'));
    }
  };

  const handleToggleDashboard = async (task: MonitoredTask) => {
    try {
      await toggleDashboardRefresh(Number(task.task_id), !task.enabled);
      toast.success(task.enabled ? t('k_dashboard_refresh_paused') : t('k_dashboard_refresh_resumed'));
      load();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('k_5fa802bf5'));
    }
  };

  const handleStopDashboard = async (task: MonitoredTask) => {
    try {
      const res = await stopDashboardRefresh(Number(task.task_id));
      toast.success(t('k_8f5669bdac', { p0: res.cancelled_runs }));
      load();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('k_fd59df83b0'));
    }
  };

  const handleStopTask = async (task: MonitoredTask) => {
    try {
      const res = await stopMonitoredTask(Number(task.task_id));
      toast.success(t('k_8f5669bdac', { p0: res.cancelled_runs }));
      load();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('k_fd59df83b0'));
    }
  };

  const handleStopRun = async (run: QueuedRun) => {
    try {
      await stopQueuedRun(run.kind, run.run_id);
      toast.success(t('k_82e116a001'));
      load();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('k_fd59df83b0'));
    }
  };

  const handleCleanupStale = async () => {
    try {
      const res = await cleanupStaleRuns();
      // DAG run/排队/节点也是本次实际清理的实例，漏计会让用户看到
      // 「没有需要清理的实例」而实际刚清了三条（结果与事实不符）。
      const total = (res.scheduled_runs || 0) + (res.report_runs || 0) + (res.sync_runs || 0)
        + (res.dashboard_refresh_runs || 0) + (res.dag?.dag_runs || 0) + (res.dag?.dag_queued_runs || 0) + (res.dag?.dag_node_runs || 0);
      toast.success(total > 0 ? t('k_765ef66697', { p0: total }) : t('k_5bdf569289'));
      load();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('k_c0dfb37b8c'));
    }
  };

  const confirmRemove = async () => {
    if (!removeTarget) return;
    try {
      if (removeKind === 'task') {
        await removeMonitoredTask(Number((removeTarget as MonitoredTask).task_id));
      } else {
        await removeMonitoredSyncTask((removeTarget as SyncTaskRow).id);
      }
      toast.success(t('k_16edb1665d'));
      setRemoveTarget(null);
      load();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || t('k_6a6b0524c7'));
    }
  };

  // 筛选/搜索/分页全部由服务端完成（前端不 filter/slice），这里只算“是否有筛选”以决定空态文案与重置按钮
  const hasTaskFilter = taskSource !== 'all' || taskStatus !== 'all' || taskType !== 'all'
    || taskKeyword.input.trim() !== '';
  const hasRunFilter = runKind !== 'all' || runStatus !== 'active' || runKeyword.input.trim() !== '';
  const hasSyncFilter = syncStatus !== 'all' || syncMode !== 'all' || syncKeyword.input.trim() !== '';

  const resetTaskFilters = () => {
    setTaskSource('all');
    setTaskStatus('all');
    setTaskType('all');
    taskKeyword.clear();
    setTaskPage(1);
  };
  const resetRunFilters = () => {
    setRunKind('all');
    setRunStatus('active');
    runKeyword.clear();
    setRunPage(1);
  };
  const resetSyncFilters = () => {
    setSyncStatus('all');
    setSyncMode('all');
    syncKeyword.clear();
    setSyncPage(1);
  };

  return (
    <div className="flex h-full min-h-0 flex-col gap-6 p-6 max-w-7xl mx-auto">
      {/* Header */}
      <div className="flex shrink-0 items-center justify-between flex-wrap gap-3">
        <div>
          <h1 className="text-xl font-bold flex items-center gap-2">
            <ListChecks className="h-5 w-5 text-primary" />
            {t('k_b3bfcc8ee9')}
          </h1>
          <p className="text-sm text-muted-foreground mt-1">
            {t('k_5b176033b7')}
          </p>
        </div>
        <div className="flex items-center gap-3">
          <label className="flex items-center gap-2 text-sm text-muted-foreground cursor-pointer">
            <Switch checked={autoRefresh} onCheckedChange={setAutoRefresh} />
            {t('k_a20f3da377')}
          </label>
          <Button variant="outline" size="sm" onClick={handleCleanupStale}>
            <AlertTriangle className="h-4 w-4 mr-1.5" />{t('k_a35a532ceb')}
          </Button>
          <Button variant="outline" size="sm" onClick={load} disabled={loading}>
            <RefreshCw className={`h-4 w-4 mr-1.5 ${loading ? 'animate-spin' : ''}`} />{t('k_38108eaa1d')}
          </Button>
        </div>
      </div>

      {/* Summary */}
      {summary && (
        <div className="grid shrink-0 grid-cols-2 md:grid-cols-6 gap-4">
          <StatCard icon={Timer} label={t("k_1b4617fcc9")} value={summary.scheduled_tasks.active} />
          <StatCard icon={RefreshCw} label={t("k_dashboard_refresh_tasks")} value={summary.dashboard_refresh_tasks?.active || 0} />
          <StatCard icon={Database} label={t("k_286b4866f7")} value={summary.system_jobs.total} />
          <StatCard icon={Activity} label={t("k_f83c5bc23a")} value={summary.runs.active} />
          <StatCard icon={AlertTriangle} label={t("k_8b0b572e65")} value={summary.runs.stuck} warn />
          <StatCard icon={XCircle} label={t("k_2e8e089ffb")} value={summary.runs.failed_total + summary.runs.timeout_total} warn />
        </div>
      )}

      {/* 页头/统计卡/页签固定，仅列表区滚动（分页条作为尾根固定在底部） */}
      <Tabs defaultValue="tasks" className="flex min-h-0 flex-1 flex-col gap-4">
        <TabsList className="shrink-0">
          <TabsTrigger value="tasks">{t("k_c97ffbda2e")}</TabsTrigger>
          <TabsTrigger value="runs">{t("k_574104d329")}</TabsTrigger>
          <TabsTrigger value="sync">{t("k_ce42176865")}</TabsTrigger>
        </TabsList>

        {/* ── Tab 1: 定时任务 ─────────────────────────────────── */}
        <TabsContent value="tasks" className="flex min-h-0 flex-1 flex-col gap-4">
          <div className="flex shrink-0 items-center gap-2 flex-wrap">
            <Select value={taskSource} onValueChange={v => { setTaskSource(v as any); setTaskPage(1); }}>
              <SelectTrigger className="w-[160px]"><SelectValue placeholder={t("k_7526ca012d")} /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t("k_f8d22fd22e")}</SelectItem>
                <SelectItem value="system">{t("k_286b4866f7")}</SelectItem>
                <SelectItem value="user">{t("k_9f782e965c")}</SelectItem>
              </SelectContent>
            </Select>
            <Select value={taskStatus} onValueChange={v => { setTaskStatus(v as any); setTaskPage(1); }}>
              <SelectTrigger className="w-[160px]"><SelectValue placeholder={t("k_62e951a692")} /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t("k_1a4c26d92d")}</SelectItem>
                <SelectItem value="enabled">{t("k_d4e9ca3dd4")}</SelectItem>
                <SelectItem value="disabled">{t("k_6c7dcbb73a")}</SelectItem>
                <SelectItem value="stuck">{t("k_8b0b572e65")}</SelectItem>
              </SelectContent>
            </Select>
            <Select value={taskType} onValueChange={v => { setTaskType(v as any); setTaskPage(1); }}>
              <SelectTrigger className="w-[160px]"><SelectValue placeholder={t("k_bb763c9e33")} /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t("k_fa6968d9f0")}</SelectItem>
                <SelectItem value="system_job">{t("k_dcc1aa5622")}</SelectItem>
                <SelectItem value="dashboard_refresh">{t("k_dashboard_refresh_tasks")}</SelectItem>
                <SelectItem value="query">{t("k_d44ea70a73")}</SelectItem>
                <SelectItem value="agent">{t("k_b96475af63")}</SelectItem>
              </SelectContent>
            </Select>
            <div className="relative">
              <Search className="h-4 w-4 absolute left-2.5 top-2.5 text-muted-foreground" />
              <Input className="pl-8 w-[220px]" placeholder={t("k_36e71ae3b5")} value={taskKeyword.input}
                     onChange={e => taskKeyword.setInput(e.target.value)} />
            </div>
            {hasTaskFilter && (
              <Button variant="ghost" size="sm" onClick={resetTaskFilters}>{t("k_3d81345303")}</Button>
            )}
          </div>

          <div className="relative min-h-0 flex-1 overflow-auto rounded-lg border">
            <table className="w-full text-sm">
              <thead className="sticky top-0 z-10 bg-muted">
                <tr>
                  <th className="text-left p-3 font-medium">{t("k_2e30469899")}</th>
                  <th className="text-left p-3 font-medium">{t("k_c63f79e636")}</th>
                  <th className="text-left p-3 font-medium">{t("k_36019dc2f4")}</th>
                  <th className="text-left p-3 font-medium">{t("k_62e951a692")}</th>
                  <th className="text-left p-3 font-medium">{t("k_416bcab8a0")}</th>
                  <th className="text-left p-3 font-medium">{t("k_64eb758abd")}</th>
                  <th className="text-left p-3 font-medium">{t("k_7905c153fa")}</th>
                  <th className="text-right p-3 font-medium">{t("k_f3ea6d345e")}</th>
                </tr>
              </thead>
              <tbody>
                {loading && tasks.length === 0 ? (
                  <tr><td colSpan={8} className="p-8 text-center text-muted-foreground">{t('k_26b5bd4947')}</td></tr>
                ) : tasks.length === 0 ? (
                  <tr><td colSpan={8} className="p-8 text-center text-muted-foreground">
                    {hasTaskFilter ? t("k_e953193d11") : t("k_15652e6de7")}
                  </td></tr>
                ) : tasks.map(task => (
                  <tr key={`${task.kind}-${task.task_id}`}
                      className="border-t hover:bg-muted/30 cursor-pointer"
                      onClick={() => openTaskDetail(task)}>
                    <td className="p-3 max-w-[260px]">
                      <div className="font-medium truncate" title={task.description}>{task.name}</div>
                      <div className="text-xs text-muted-foreground truncate">
                        {taskTypeLabel(task)}
                        {task.ownership === 'unclaimed' && t('k_0d4dbe306d')}
                      </div>
                    </td>
                    <td className="p-3">
                      {task.source === 'system'
                        ? <Badge variant="outline" className="bg-primary/10 text-primary border-primary/20">{t("k_ae8da0a608")}</Badge>
                        : <Badge variant="outline">{t("k_56964390ec")}</Badge>}
                    </td>
                    <td className="p-3 text-muted-foreground">{task.schedule || '—'}</td>
                    <td className="p-3">
                      {task.kind === 'system_job'
                        ? <StatusBadge status={task.enabled ? 'running' : 'paused'} />
                        : <StatusBadge status={task.enabled ? 'running' : 'cancelled'} />}
                      {task.stuck_runs > 0 && (
                        <Badge variant="outline" className="ml-1 bg-red-500/10 text-red-500 border-red-500/20">
                          {t('k_e6b843f63f', { p0: task.stuck_runs })}</Badge>
                      )}
                    </td>
                    <td className="p-3">
                      <div className="flex items-center gap-1.5">
                        <span>{fmtTime(task.last_run_at)}</span>
                        {task.last_status && <StatusBadge status={task.last_status} />}
                      </div>
                      {task.kind === 'system_job' && task.last_result && (
                        <div className="text-xs text-muted-foreground truncate max-w-[220px]" title={task.last_result}>
                          {task.last_result}
                        </div>
                      )}
                    </td>
                    <td className="p-3">{task.run_count}</td>
                    <td className="p-3">{task.active_runs}</td>
                    <td className="p-3" onClick={e => e.stopPropagation()}>
                      <div className="flex items-center justify-end gap-1">
                        {task.kind === 'dashboard_refresh' ? (
                          <>
                            {/* 立即刷新用 RefreshCw，与暂停/恢复的 Play/Pause 区分开：
                                早先两者都是 Play，任务停用后一行里出现两个一模一样的 ▶（用户无法分辨哪个是跑一次）。 */}
                            <Button variant="ghost" size="sm" title={t('k_dashboard_refresh_trigger')}
                                    onClick={() => handleTriggerDashboard(task)}><RefreshCw className="h-4 w-4" /></Button>
                            <Button variant="ghost" size="sm"
                                    title={task.enabled ? t('k_dashboard_refresh_pause') : t('k_dashboard_refresh_resume')}
                                    onClick={() => handleToggleDashboard(task)}>
                              {task.enabled ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
                            </Button>
                            <Button variant="ghost" size="sm" title={t('k_42156672d4')}
                                    onClick={() => handleStopDashboard(task)}><Square className="h-4 w-4" /></Button>
                          </>
                        ) : task.kind === 'system_job' ? (
                          <>
                            <Button variant="ghost" size="sm" title={task.enabled ? t('k_7da47ee794') : t('k_b88b276e2a')}
                                    onClick={() => handlePauseJob(task, task.enabled)}>
                              {task.enabled ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
                            </Button>
                            <Button variant="ghost" size="sm" disabled title={t("k_c263c50822")}>
                              <Trash2 className="h-4 w-4" />
                            </Button>
                          </>
                        ) : (
                          <>
                            <Button variant="ghost" size="sm" title={t("k_42156672d4")}
                                    disabled={!task.enabled && task.active_runs === 0}
                                    onClick={() => handleStopTask(task)}>
                              <Square className="h-4 w-4" />
                            </Button>
                            <Button variant="ghost" size="sm" title={t("k_e2e82ef6f9")}
                                    onClick={() => { setRemoveKind('task'); setRemoveTarget(task); }}>
                              <Trash2 className="h-4 w-4" />
                            </Button>
                          </>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <PaginationBar
            className="shrink-0"
            page={taskPage}
            pageSize={PAGE_SIZE}
            total={tasksTotal}
            busy={loading}
            onChange={(p: number) => setTaskPage(p)}
            onPageSizeChange={(n: number) => { setPageSize(n); setTaskPage(1); setRunPage(1); setSyncPage(1); }}
          />
        </TabsContent>

        {/* ── Tab 2: 队列任务 ─────────────────────────────────── */}
        <TabsContent value="runs" className="flex min-h-0 flex-1 flex-col gap-4">
          <div className="flex shrink-0 items-center gap-2 flex-wrap">
            <Select value={runKind} onValueChange={v => { setRunKind(v as any); setRunPage(1); }}>
              <SelectTrigger className="w-[160px]"><SelectValue placeholder={t("k_6ab6c14f48")} /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t("k_e4d036776f")}</SelectItem>
                <SelectItem value="scheduled">{t("k_225dd64c40")}</SelectItem>
                <SelectItem value="report">{t("k_8be9be9eb2")}</SelectItem>
                <SelectItem value="sync">{t("k_6579270bad")}</SelectItem>
                <SelectItem value="dashboard_refresh">{t("k_dashboard_refresh_kind")}</SelectItem>
              </SelectContent>
            </Select>
            <Select value={runStatus} onValueChange={v => { setRunStatus(v); setRunPage(1); }}>
              <SelectTrigger className="w-[160px]"><SelectValue placeholder={t("k_62e951a692")} /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t("k_1a4c26d92d")}</SelectItem>
                <SelectItem value="active">{t("k_f83c5bc23a")}</SelectItem>
                <SelectItem value="stuck">{t("k_5a55e67093")}</SelectItem>
                <SelectItem value="success">{t("k_51991a5d11")}</SelectItem>
                <SelectItem value="partial">{t("k_2f2b7e05e3")}</SelectItem>
                <SelectItem value="failed">{t("k_3e3c8068bb")}</SelectItem>
                <SelectItem value="timeout">{t("k_ff06c243d7")}</SelectItem>
                <SelectItem value="cancelled">{t("k_a5ffdc95ee")}</SelectItem>
              </SelectContent>
            </Select>
            <span className="text-sm text-muted-foreground">{t('k_1d961ef9b0', { p0: runsTotal })}</span>
            <div className="relative">
              <Search className="h-4 w-4 absolute left-2.5 top-2.5 text-muted-foreground" />
              <Input className="pl-8 w-[220px]" placeholder={t("k_36e71ae3b5")} value={runKeyword.input}
                     onChange={e => runKeyword.setInput(e.target.value)} />
            </div>
            {hasRunFilter && (
              <Button variant="ghost" size="sm" onClick={resetRunFilters}>{t("k_3d81345303")}</Button>
            )}
          </div>

          <div className="relative min-h-0 flex-1 overflow-auto rounded-lg border">
            <table className="w-full text-sm">
              <thead className="sticky top-0 z-10 bg-muted">
                <tr>
                  <th className="text-left p-3 font-medium">{t("k_2e30469899")}</th>
                  <th className="text-left p-3 font-medium">{t("k_cd35413f05")}</th>
                  <th className="text-left p-3 font-medium">{t("k_62e951a692")}</th>
                  <th className="text-left p-3 font-medium">{t("k_acf014bff8")}</th>
                  <th className="text-left p-3 font-medium">{t("k_e8868af6eb")}</th>
                  <th className="text-left p-3 font-medium">{t("k_a9704e1997")}</th>
                  <th className="text-left p-3 font-medium">Worker</th>
                  <th className="text-left p-3 font-medium">{t("k_0a2c91cec6")}</th>
                  <th className="text-right p-3 font-medium">{t("k_f3ea6d345e")}</th>
                </tr>
              </thead>
              <tbody>
                {loading && runs.length === 0 ? (
                  <tr><td colSpan={9} className="p-8 text-center text-muted-foreground">{t('k_26b5bd4947')}</td></tr>
                ) : runs.length === 0 ? (
                  <tr><td colSpan={9} className="p-8 text-center text-muted-foreground">
                    {hasRunFilter ? t("k_e953193d11") : t("k_4bbc49b9ea")}
                  </td></tr>
                ) : runs.map(run => (
                  <tr key={`${run.kind}-${run.run_id}`}
                      className={`border-t hover:bg-muted/30 cursor-pointer ${run.stuck ? 'bg-red-500/5' : ''}`}
                      onClick={() => setDetailRun(run)}>
                    <td className="p-3 max-w-[220px]">
                      <div className="font-medium truncate">{run.task_name || t('k_e417f2d167')}</div>
                      <div className="text-xs text-muted-foreground">{t('k_054d0f784f', { p0: run.trigger_type || '—' })}</div>
                    </td>
                    <td className="p-3 text-muted-foreground">{RUN_KIND_LABEL[run.kind] || run.kind}</td>
                    <td className="p-3">
                      <div className="flex items-center gap-1.5">
                        <StatusBadge status={run.normalized_status} />
                        {run.stuck && (
                          <Badge variant="outline" className="bg-red-500/10 text-red-500 border-red-500/20">{t("k_5a55e67093")}</Badge>
                        )}
                      </div>
                    </td>
                    <td className="p-3">{runProgress(run)}</td>
                    <td className="p-3">{fmtTime(run.started_at)}</td>
                    <td className="p-3">{fmtElapsed(run)}</td>
                    <td className="p-3 text-muted-foreground">{run.worker_id || '—'}</td>
                    <td className="p-3 max-w-[240px]">
                      <div className="truncate text-muted-foreground"
                           title={run.result_summary || run.error_hint || ''}>
                        {run.result_summary || run.error_hint || '—'}
                      </div>
                    </td>
                    <td className="p-3 text-right" onClick={e => e.stopPropagation()}>
                      {(run.raw_status === 'queued' || run.raw_status === 'running') ? (
                        <Button variant="ghost" size="sm" title={t("k_578e6e096e")}
                                onClick={() => handleStopRun(run)}>
                          <Square className="h-4 w-4" />
                        </Button>
                      ) : <span className="text-xs text-muted-foreground">—</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <PaginationBar
            className="shrink-0"
            page={runPage}
            pageSize={PAGE_SIZE}
            total={runsTotal}
            busy={loading}
            onChange={(p: number) => setRunPage(p)}
            onPageSizeChange={(n: number) => { setPageSize(n); setTaskPage(1); setRunPage(1); setSyncPage(1); }}
            hideWhenSingle
          />
        </TabsContent>

        {/* ── Tab 3: 同步任务 ─────────────────────────────────── */}
        <TabsContent value="sync" className="relative min-h-0 flex-1 space-y-6 overflow-auto">
          <section className="space-y-2">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <Database className="h-4 w-4" />{t('k_6dd36a4c12')}
            </h2>
            <div className="flex shrink-0 items-center gap-2 flex-wrap">
              <Select value={syncStatus} onValueChange={v => { setSyncStatus(v as any); setSyncPage(1); }}>
                <SelectTrigger className="w-[160px]"><SelectValue placeholder={t("k_62e951a692")} /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{t("k_1a4c26d92d")}</SelectItem>
                  <SelectItem value="active">{t("k_d4e9ca3dd4")}</SelectItem>
                  <SelectItem value="inactive">{t("k_6c7dcbb73a")}</SelectItem>
                  <SelectItem value="running">{t("k_7905c153fa")}</SelectItem>
                </SelectContent>
              </Select>
              <Select value={syncMode} onValueChange={v => { setSyncMode(v as any); setSyncPage(1); }}>
                <SelectTrigger className="w-[160px]"><SelectValue placeholder={t("k_c15748bd6f")} /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{t("k_778fc8f994")}</SelectItem>
                  <SelectItem value="full">{t("k_07a5db8b5e")}</SelectItem>
                  <SelectItem value="incremental">{t("k_6078bac61a")}</SelectItem>
                </SelectContent>
              </Select>
              <div className="relative">
                <Search className="h-4 w-4 absolute left-2.5 top-2.5 text-muted-foreground" />
                <Input className="pl-8 w-[220px]" placeholder={t("k_36e71ae3b5")} value={syncKeyword.input}
                       onChange={e => syncKeyword.setInput(e.target.value)} />
              </div>
              {hasSyncFilter && (
                <Button variant="ghost" size="sm" onClick={resetSyncFilters}>{t("k_3d81345303")}</Button>
              )}
            </div>
            <div className="border rounded-lg overflow-hidden">
              <table className="w-full text-sm">
                <thead className="bg-muted/50">
                  <tr>
                    <th className="text-left p-3 font-medium">{t("k_2e30469899")}</th>
                    <th className="text-left p-3 font-medium">{t("k_3cc9cef15c")}</th>
                    <th className="text-left p-3 font-medium">{t("k_36019dc2f4")}</th>
                    <th className="text-left p-3 font-medium">{t("k_62e951a692")}</th>
                    <th className="text-left p-3 font-medium">{t("k_416bcab8a0")}</th>
                    <th className="text-left p-3 font-medium">{t("k_7905c153fa")}</th>
                    <th className="text-right p-3 font-medium">{t("k_f3ea6d345e")}</th>
                  </tr>
                </thead>
                <tbody>
                  {loading && syncTasks.length === 0 ? (
                    <tr><td colSpan={7} className="p-8 text-center text-muted-foreground">{t('k_26b5bd4947')}</td></tr>
                  ) : syncTasks.length === 0 ? (
                    <tr><td colSpan={7} className="p-8 text-center text-muted-foreground">
                      {hasSyncFilter ? t("k_e953193d11") : t("k_0e7aa874aa")}
                    </td></tr>
                  ) : syncTasks.map(task => (
                    <tr key={task.id} className="border-t hover:bg-muted/30 cursor-pointer"
                        onClick={() => openSyncDetail(task)}>
                      <td className="p-3">
                        <div className="font-medium">{task.name}</div>
                        <div className="text-xs text-muted-foreground truncate max-w-[240px]" title={task.description}>
                          {task.description || `${task.source_type || '—'} → ${task.target_type || '—'}`}
                        </div>
                      </td>
                      <td className="p-3 text-muted-foreground">{task.sync_mode || '—'}</td>
                      <td className="p-3 text-muted-foreground">{task.schedule_cron || t('k_2a3e7f5c38')}</td>
                      <td className="p-3">
                        <div className="flex items-center gap-2">
                          <Switch checked={!!task.is_active}
                                  onCheckedChange={async v => {
                                    try {
                                      await toggleMonitoredSyncTask(task.id, v);
                                      toast.success(v ? t('k_53ace4305f') : t('k_6c7dcbb73a'));
                                      load();
                                    } catch (error: any) {
                                      toast.error(error?.response?.data?.detail || t('k_5fa802bef5'));
                                    }
                                  }} />
                          {task.last_status && <StatusBadge status={task.last_status} />}
                        </div>
                      </td>
                      <td className="p-3">{fmtTime(task.last_run_at)}</td>
                      <td className="p-3">{task.active_runs}</td>
                      <td className="p-3" onClick={e => e.stopPropagation()}>
                        <div className="flex items-center justify-end gap-1">
                          <Button variant="ghost" size="sm" title={t("k_42156672d4")}
                                  disabled={!task.is_active && task.active_runs === 0}
                                  onClick={async () => {
                                    try {
                                      const res = await stopMonitoredSyncTask(task.id);
                                      toast.success(t('k_8a4c64bd8f', { p0: res.cancelled_runs }));
                                      load();
                                    } catch (error: any) {
                                      toast.error(error?.response?.data?.detail || t('k_fd59df83b0'));
                                    }
                                  }}>
                            <Square className="h-4 w-4" />
                          </Button>
                          <Button variant="ghost" size="sm" title={t("k_20b8ec995d")}
                                  onClick={() => { setRemoveKind('sync'); setRemoveTarget(task); }}>
                            <Trash2 className="h-4 w-4" />
                          </Button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {/* 本页签含三段内容，整段滚动；分页条 sticky 贴底，列表在视内时始终可见 */}
            <PaginationBar
              className="sticky bottom-0 z-10"
              page={syncPage}
              pageSize={PAGE_SIZE}
              total={syncTotal}
              busy={loading}
              onChange={(p: number) => setSyncPage(p)}
              onPageSizeChange={(n: number) => { setPageSize(n); setTaskPage(1); setRunPage(1); setSyncPage(1); }}
            />
          </section>

          <section className="space-y-2">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <Activity className="h-4 w-4" />{t('k_a478de7690')}
              <Button variant="ghost" size="sm" className="ml-auto" onClick={() => navigate('/data/sync/dag')}>
                {t('k_4abb51c38e')}
              </Button>
            </h2>
            <div className="border rounded-lg overflow-hidden">
              <table className="w-full text-sm">
                <thead className="bg-muted/50">
                  <tr>
                    <th className="text-left p-3 font-medium">{t("k_cc19798b0c")}</th>
                    <th className="text-left p-3 font-medium">{t("k_27eccf9785")}</th>
                    <th className="text-left p-3 font-medium">{t("k_62e951a692")}</th>
                    <th className="text-left p-3 font-medium">{t("k_e840cd6f1e")}</th>
                    <th className="text-left p-3 font-medium">{t("k_79cc871ca9")}</th>
                    <th className="text-left p-3 font-medium">{t("k_76b9880829")}</th>
                    <th className="text-right p-3 font-medium">{t("k_f3ea6d345e")}</th>
                  </tr>
                </thead>
                <tbody>
                  {dagRuns.length === 0 ? (
                    <tr><td colSpan={7} className="p-8 text-center text-muted-foreground">{t("k_e4186ac887")}</td></tr>
                  ) : dagRuns.map(run => (
                    <tr key={run.id} className="border-t hover:bg-muted/30">
                      <td className="p-3 font-medium">{run.workflow_name || t('k_0bf6901124', { p0: run.workflow_id })}</td>
                      <td className="p-3 text-muted-foreground">{run.trigger_type}</td>
                      <td className="p-3"><StatusBadge status={run.status} /></td>
                      <td className="p-3 text-muted-foreground">{t('k_7b0507b1df', { p0: run.node_count ?? '—' })}</td>
                      <td className="p-3">{fmtTime(run.started_at)}</td>
                      <td className="p-3">{fmtTime(run.finished_at)}</td>
                      <td className="p-3 text-right">
                        <Button variant="ghost" size="sm"
                                onClick={() => navigate(`/data/sync/dag-runs/${run.id}`, { state: { from: '/system/task-monitor' } })}>
                          {t('k_4f55ee1e68')}
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          <section className="space-y-2">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <Clock className="h-4 w-4" />{tr('k_416a2d258b')}{' '}<span className="text-xs font-normal text-muted-foreground">
                {t('k_cd6b0ea232')}
              </span>
            </h2>
            <div className="border rounded-lg overflow-hidden">
              <table className="w-full text-sm">
                <thead className="bg-muted/50">
                  <tr>
                    <th className="text-left p-3 font-medium">{t("k_85eb6d1ab7")}</th>
                    <th className="text-left p-3 font-medium">{t("k_928728223d")}</th>
                    <th className="text-left p-3 font-medium">{t("k_62e951a692")}</th>
                    <th className="text-left p-3 font-medium">{t("k_6decd8ba8a")}</th>
                    <th className="text-left p-3 font-medium">{t("k_ab3656a956")}</th>
                  </tr>
                </thead>
                <tbody>
                  {kbRows.length === 0 ? (
                    <tr><td colSpan={5} className="p-8 text-center text-muted-foreground">{t("k_c191a30ec6")}</td></tr>
                  ) : kbRows.map(row => (
                    <tr key={row.model_id} className="border-t hover:bg-muted/30">
                      <td className="p-3 font-medium">{row.model_name}</td>
                      <td className="p-3 text-muted-foreground">{row.synced_version || '—'}</td>
                      <td className="p-3"><StatusBadge status={row.status === 'success' ? 'success' : 'failed'} /></td>
                      <td className="p-3">{fmtTime(row.synced_at)}</td>
                      <td className="p-3 max-w-[280px]">
                        <div className="truncate text-muted-foreground" title={row.error_hint}>{row.error_hint || '—'}</div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </TabsContent>
      </Tabs>

      {/* 任务详情（定时任务 / 系统内置任务） */}
      <Dialog open={!!detailTask} onOpenChange={open => { if (!open) setDetailTask(null); }}>
        <DialogContent className="max-w-3xl">
          <DialogHeader>
            <DialogTitle>{detailTask?.name}</DialogTitle>
            <DialogDescription>
              {detailTask?.source === 'system' ? t('k_286b4866f7') : t('k_a960a3b080')}
              {detailTask?.description ? ` · ${detailTask.description}` : ''}
            </DialogDescription>
          </DialogHeader>
          {detailTask && (
            <div className="space-y-4 text-sm">
              <div className="grid grid-cols-2 gap-3">
                <div><span className="text-muted-foreground">{t("k_40c038ae23")}</span>
                  {taskTypeLabel(detailTask)}
                </div>
                <div><span className="text-muted-foreground">{t("k_baa09a2f5d")}</span>
                  {detailTask.schedule || '—'}
                  {detailTask.timezone ? `（${detailTask.timezone}）` : ''}
                </div>
                <div><span className="text-muted-foreground">{t("k_ee1a71ad74")}</span>
                  {detailTask.owner_name}{detailTask.ownership === 'unclaimed' ? t('k_0552c05c26') : ''}
                </div>
                <div><span className="text-muted-foreground">{t("k_882c4b8269")}</span>
                  {detailTask.enabled ? t('k_c16e2ef8ba') : detailTask.kind === 'system_job' ? t('k_a2d930fd03') : t('k_6c7dcbb73a')}
                </div>
                <div><span className="text-muted-foreground">{t("k_ec6be5e49e")}</span>
                  {fmtTime(detailTask.last_run_at)}
                  {detailTask.last_status && <span className="ml-1.5"><StatusBadge status={detailTask.last_status} /></span>}
                </div>
                <div><span className="text-muted-foreground">{t("k_54d0f046e5")}</span>{detailTask.run_count} {tr('k_7229ecc631')}</div>
                <div><span className="text-muted-foreground">{t("k_6b8aa6fecb")}</span>{detailTask.active_runs}</div>
                <div><span className="text-muted-foreground">{t("k_fc6a3587c6")}</span>
                  <span className={detailTask.stuck_runs > 0 ? 'text-destructive font-medium' : ''}>
                    {detailTask.stuck_runs}
                  </span>
                </div>
                {detailTask.kind === 'system_job' ? (
                  <>
                    <div><span className="text-muted-foreground">{t("k_dd374c1333")}</span>{fmtTime(detailTask.paused_at)}</div>
                    <div><span className="text-muted-foreground">{t("k_4aec93a2e5")}</span>{detailTask.paused_by || '—'}</div>
                  </>
                ) : (
                  <>
                    <div><span className="text-muted-foreground">{t("k_ed72d00d99")}</span>
                      {detailTask.questions_total ?? '—'} {tr('k_29645b5090')}{' '}</div>
                    <div><span className="text-muted-foreground">{t("k_0f50091697")}</span>
                      {detailTask.timeout_seconds ? t('k_ed6e7d9cbc', { p0: detailTask.timeout_seconds }) : '—'}
                    </div>
                  </>
                )}
              </div>

              {detailTask.kind === 'system_job' ? (
                <div>
                  <div className="text-muted-foreground mb-1">{t("k_f1b432750f")}</div>
                  <div className="p-2 rounded bg-muted/50 whitespace-pre-wrap">
                    {detailTask.last_result || t('k_5648b52763')}
                  </div>
                </div>
              ) : (
                <div className="space-y-2">
                  <div className="text-muted-foreground">{t("k_8d5a896920")}</div>
                  <RunHistoryTable runs={taskRuns} loading={taskRunsLoading}
                    onOpenRun={run => { setDetailTask(null); setDetailRun(run); }} />
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            {detailTask && detailTask.kind === 'system_job' ? (
              <Button variant="outline" onClick={() => { handlePauseJob(detailTask, detailTask.enabled); setDetailTask(null); }}>
                {detailTask.enabled ? <Pause className="h-4 w-4 mr-1.5" /> : <Play className="h-4 w-4 mr-1.5" />}
                {detailTask.enabled ? t('k_8d63ef388e') : t('k_c7db6d4f1a')}
              </Button>
            ) : detailTask && (
              <>
                <Button variant="outline" onClick={() => { handleStopTask(detailTask); setDetailTask(null); }}>
                  <Square className="h-4 w-4 mr-1.5" />{t('k_095e938e2a')}
                </Button>
                <Button variant="destructive" onClick={() => {
                  setRemoveKind('task'); setRemoveTarget(detailTask); setDetailTask(null);
                }}>
                  <Trash2 className="h-4 w-4 mr-1.5" />{t('k_86048b4fea')}
                </Button>
              </>
            )}
            <Button variant="outline" onClick={() => setDetailTask(null)}>{t("k_6c14bd7f6f")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 同步任务详情 */}
      <Dialog open={!!detailSync} onOpenChange={open => { if (!open) setDetailSync(null); }}>
        <DialogContent className="max-w-3xl">
          <DialogHeader>
            <DialogTitle>{detailSync?.name}</DialogTitle>
            <DialogDescription>{detailSync?.description || t('k_6dd36a4c12')}</DialogDescription>
          </DialogHeader>
          {detailSync && (
            <div className="space-y-4 text-sm">
              <div className="grid grid-cols-2 gap-3">
                <div><span className="text-muted-foreground">{t("k_2bd306908f")}</span>{detailSync.sync_mode || '—'}</div>
                <div><span className="text-muted-foreground">{t("k_56441cdbc8")}</span>
                  {detailSync.source_type || '—'} → {detailSync.target_type || '—'}
                </div>
                <div><span className="text-muted-foreground">{t("k_baa09a2f5d")}</span>{detailSync.schedule_cron || t('k_0cc990ba99')}</div>
                <div><span className="text-muted-foreground">{t("k_882c4b8269")}</span>{detailSync.is_active ? t('k_c16e2ef8ba') : t('k_6c7dcbb73a')}</div>
                <div><span className="text-muted-foreground">{t("k_ec6be5e49e")}</span>
                  {fmtTime(detailSync.last_run_at)}
                  {detailSync.last_status && <span className="ml-1.5"><StatusBadge status={detailSync.last_status} /></span>}
                </div>
                <div><span className="text-muted-foreground">{t("k_54d0f046e5")}</span>{detailSync.run_count} {tr('k_7229ecc631')}</div>
                <div><span className="text-muted-foreground">{t("k_6b8aa6fecb")}</span>{detailSync.active_runs}</div>
              </div>
              <div className="space-y-2">
                <div className="text-muted-foreground">{t("k_8d5a896920")}</div>
                <RunHistoryTable runs={taskRuns} loading={taskRunsLoading}
                  onOpenRun={run => { setDetailSync(null); setDetailRun(run); }} />
              </div>
            </div>
          )}
          <DialogFooter>
            {detailSync && (
              <>
                <Button variant="outline" onClick={async () => {
                  try {
                    const res = await stopMonitoredSyncTask(detailSync.id);
                    toast.success(t('k_8a4c64bd8f', { p0: res.cancelled_runs }));
                    setDetailSync(null);
                    load();
                  } catch (error: any) {
                    toast.error(error?.response?.data?.detail || t('k_fd59df83b0'));
                  }
                }}>
                  <Square className="h-4 w-4 mr-1.5" />{t('k_095e938e2a')}
                </Button>
                <Button variant="destructive" onClick={() => {
                  setRemoveKind('sync'); setRemoveTarget(detailSync); setDetailSync(null);
                }}>
                  <Trash2 className="h-4 w-4 mr-1.5" />{t('k_86048b4fea')}
                </Button>
              </>
            )}
            <Button variant="outline" onClick={() => setDetailSync(null)}>{t("k_6c14bd7f6f")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 执行实例详情 */}
      <Dialog open={!!detailRun} onOpenChange={open => { if (!open) setDetailRun(null); }}>
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle>{t("k_7ece65d16c")}</DialogTitle>
            <DialogDescription>
              {detailRun ? `${detailRun.task_name || tr('k_e417f2d167')} · ${RUN_KIND_LABEL[detailRun.kind] || detailRun.kind}` : ''}
            </DialogDescription>
          </DialogHeader>
          {detailRun && (
            <div className="space-y-3 text-sm">
              <div className="grid grid-cols-2 gap-3">
                <div><span className="text-muted-foreground">{t("k_bf0ac89783")}</span><StatusBadge status={detailRun.normalized_status} /></div>
                <div><span className="text-muted-foreground">{t("k_b576c74e33")}</span>{detailRun.trigger_type || '—'}</div>
                <div><span className="text-muted-foreground">{t("k_68bf8fa2d4")}</span>{fmtTime(detailRun.started_at)}</div>
                <div><span className="text-muted-foreground">{t("k_c57df104eb")}</span>{fmtTime(detailRun.finished_at)}</div>
                <div><span className="text-muted-foreground">{t("k_c8b22316eb")}</span>{fmtElapsed(detailRun)}</div>
                <div><span className="text-muted-foreground">Worker：</span>{detailRun.worker_id || '—'}</div>
                <div><span className="text-muted-foreground">{t("k_960bcbcd93")}</span>{runProgress(detailRun)}</div>
                <div><span className="text-muted-foreground">{t("k_32aa10ff4b")}</span>{detailRun.stage_error_code || '—'}</div>
              </div>
              <div>
                <div className="text-muted-foreground mb-1">{t("k_46be292ff4")}</div>
                <div className="p-2 rounded bg-muted/50 whitespace-pre-wrap">
                  {detailRun.result_summary || '—'}
                </div>
              </div>
              {detailRun.error_hint && (
                <div>
                  <div className="text-muted-foreground mb-1">{t("k_87a7db7f60")}</div>
                  <div className="p-2 rounded bg-destructive/10 text-destructive whitespace-pre-wrap">
                    {detailRun.error_hint}
                  </div>
                </div>
              )}
              {detailRun.stuck && (
                <div className="flex items-center gap-2 text-destructive">
                  <AlertTriangle className="h-4 w-4" />
                  {t('k_b7031bc1ad')}
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            {detailRun && (detailRun.raw_status === 'queued' || detailRun.raw_status === 'running') && (
              <Button variant="outline" onClick={() => { handleStopRun(detailRun); setDetailRun(null); }}>
                <Square className="h-4 w-4 mr-1.5" />{t('k_095e938e2a')}
              </Button>
            )}
            <Button variant="outline" onClick={() => setDetailRun(null)}>{t("k_6c14bd7f6f")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 移除确认 */}
      <Dialog open={!!removeTarget} onOpenChange={open => { if (!open) setRemoveTarget(null); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("k_f852f6235c")}</DialogTitle>
            <DialogDescription>
              {t('k_29381f5ce1', { p0: removeTarget?.name })}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setRemoveTarget(null)}>{t("k_4d0b4688c7")}</Button>
            <Button variant="destructive" onClick={confirmRemove}>
              <Trash2 className="h-4 w-4 mr-1.5" />{t('k_86048b4fea')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
