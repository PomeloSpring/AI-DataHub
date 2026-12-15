/**
 * 评测运行面板：服务端检索与分页 / 触发与进度轮询 / 结果抽屉（筛选分页）/ 失败聚类 / 就地处置。
 *
 * 四处针对旧版缺陷的修正：
 *  1. 列表筛选与分页全部下推服务端：旧版固定 limit=50 拉一屏，历史运行（实测 276 条）
 *     既翻不到也筛不出，“只看回退的那几次”只能靠人眼。
 *  2. 旧版 async 触发后轮询列表找那条运行，却按 `r.suite === 'all'` 匹配——库里根本
 *     没有 suite='all' 的行（后台任务按层各建一条），于是要么等超时要么看错行。
 *     现在先按 id 发现新运行，再单独查这一条状态（GET /eval/runs/{id}）。
 *  3. 结果抽屉的问句/契约改由服务端 join 用例表带回：用例列表已改成分页，
 *     旧的前端 caseIndex 只剩当页，不在页内的失败条目“转候选/标缺陷”直接找不到用例。
 *  4. 失败按原因聚类保留，但分母说清是「当页」还是「本次运行」——筛完后的条数
 *     不能冒充本次运行共几条。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select';
import { toast } from '@/lib/toast';
import PaginationBar, { DEFAULT_PAGE_SIZE } from '@/components/PaginationBar';
import { useKeywordFilter } from '@/hooks/useKeywordFilter';
import { Play, X } from 'lucide-react';
import client from '@/api/client';
import {
  GATE_VIEW_LABEL, RUN_STATUS_OPTIONS, SUITE_LABEL, SYNC_SUITES, TRIGGER_LABEL,
  clusterKey, expectList, pct,
  type CapabilityMeta, type EvalRun, type RunResult, type SuiteMeta,
} from './shared';
import { useTranslation } from 'react-i18next';
import { t as tr } from '@/i18n/runtime';

interface Props {
  suites: SuiteMeta[];
  capabilities: CapabilityMeta[];
  /** 壳层「刷新」按钮：递增即重拉当前筛选结果 */
  refreshToken: number;
  /** 跑完/就地改状态后通知壳层刷新发布前检查与覆盖矩阵 */
  onChanged: () => void;
}

const POLL_MS = 2000;
const POLL_MAX = 60;   // 最多约 2 分钟；超了就停下来说明情况，不无限转圈假装在跑

export default function EvalRunsPanel({
  suites, capabilities, refreshToken, onChanged,
}: Props) {
  const { t } = useTranslation('ui');
  const [runs, setRuns] = useState<EvalRun[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [suiteF, setSuiteF] = useState('');
  const [statusF, setStatusF] = useState('all');
  const [triggerF, setTriggerF] = useState('all');
  const [gateF, setGateF] = useState('all');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');
  const keyword = useKeywordFilter(() => setPage(1));
  const hasFilter = Boolean(suiteF || statusF !== 'all' || triggerF !== 'all'
    || gateF !== 'all' || dateFrom || dateTo || keyword.committed.trim());
  const [loading, setLoading] = useState(false);
  const [reload, setReload] = useState(0);
  const [detail, setDetail] = useState<EvalRun | null>(null);
  const [results, setResults] = useState<RunResult[]>([]);
  const [resultTotal, setResultTotal] = useState(0);
  const [runStats, setRunStats] = useState({ total: 0, passed: 0, failed: 0 });
  const [resultState, setResultState] = useState('all');
  const [resultPage, setResultPage] = useState(1);
  const [resultPageSize, setResultPageSize] = useState(DEFAULT_PAGE_SIZE);
  const resultKeyword = useKeywordFilter(() => setResultPage(1));
  const [resultLoading, setResultLoading] = useState(false);
  const [pending, setPending] = useState<{ runId: number; suite: string; before: number } | null>(null);
  const [triage, setTriage] = useState<{ kind: 'candidate' | 'status'; r: RunResult } | null>(null);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const polls = useRef(0);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await client.get('/eval/runs', {
        params: {
          suite: suiteF || undefined, status: statusF, trigger: triggerF, gate: gateF,
          keyword: keyword.committed.trim() || undefined,
          date_from: dateFrom || undefined, date_to: dateTo || undefined,
          page, page_size: pageSize,
        },
      });
      const items = expectList(data, tr('k_408cd702ca')) as EvalRun[];
      setRuns(items);
      setTotal(Number(data.total) || 0);
      // 当前页被筛空时回到上一页，不停在空白页
      if (items.length === 0 && page > 1) setPage(page - 1);
    } catch (e: any) {
      toast.error(e.message || e.response?.data?.detail || t('k_21ad12cf48'));
    } finally {
      setLoading(false);
    }
  }, [suiteF, statusF, triggerF, gateF, keyword.committed, dateFrom, dateTo,
      page, pageSize, reload, refreshToken, t]);

  useEffect(() => { load(); }, [load]);

  const resetFilters = () => {
    setSuiteF(''); setStatusF('all'); setTriggerF('all'); setGateF('all');
    setDateFrom(''); setDateTo('');
    keyword.clear();
    setPage(1);
  };


  const trigger = async (target: string, mode: 'sync' | 'async') => {
    try {
      // 列表按 id DESC，首行就是当前最新一条；用它作为“新运行”的分界
      const before = runs.length ? Math.max(...runs.map(r => Number(r.id) || 0)) : 0;
      const { data } = await client.post('/eval/runs', { suite: target, mode, trigger_type: 'manual' });
      if (mode === 'async') {
        toast.success(data.note || t('k_8dce38692a'));
        // 投递后自动轮询，不再要求用户手动刷新来确认有没有跑起来
        setPending({ runId: Number(data.run_id) || 0, suite: target, before });
        polls.current = 0;
      } else {
        const rep = data?.report?.suites ? data.report.suites[target] : data?.report;
        if (rep) {
          const ok = rep.release_ok !== false;
          toast[ok ? 'success' : 'error'](
            `${SUITE_LABEL[rep.suite] || rep.suite}：${rep.passed}/${rep.total} · `
            + tr('k_c7fb3dc4f6', { p0: rep.verdict || '', p1: rep.floor_verdict || '' }),
          );
        } else {
          toast.success(t('k_ac782dbd7c'));
        }
      }
      setReload(n => n + 1);
      onChanged();
    } catch (e: any) {
      toast.error(e.response?.data?.detail || t('k_c777cf0ba9'));
    }
  };

  // async 运行进度轮询：先发现新运行 id，再单查这一条；到 done/failed 就停，
  // 超时明确告知而不是默默转圈
  useEffect(() => {
    if (!pending) return;
    const timer = setInterval(async () => {
      polls.current += 1;
      if (polls.current > POLL_MAX) {
        setPending(null);
        toast.error(t('k_edc7e1e614', { p0: Math.round(POLL_MAX * POLL_MS / 1000) }));
        return;
      }
      try {
        if (!pending.runId) {
          // 后台任务按层各建一条运行记录，只能按 id 增量发现那一条
          const { data } = await client.get('/eval/runs', {
            params: {
              page: 1, page_size: 10,
              suite: pending.suite === 'all' ? undefined : pending.suite,
            },
          });
          const found = (expectList(data, tr('k_408cd702ca')) as EvalRun[])
            .filter(r => Number(r.id) > pending.before)
            .sort((a, b) => Number(b.id) - Number(a.id));
          if (found.length) setPending(p => (p ? { ...p, runId: Number(found[0].id) } : p));
          return;
        }
        const { data } = await client.get(`/eval/runs/${pending.runId}`);
        const mine = data as EvalRun;
        if (mine && ['done', 'failed'].includes(mine.status)) {
          setPending(null);
          setReload(n => n + 1);
          onChanged();
          if (mine.status === 'failed') {
            toast.error(tr('k_541866badf', { p0: mine.id, p1: mine.error || tr('k_32d298d0a3') }));
          } else {
            toast.success(
              t('k_ace6968b40', { p0: mine.id, p1: SUITE_LABEL[mine.suite] || mine.suite })
              + `${mine.passed}/${mine.total}${mine.floor_ok ? '' : tr('k_e1f9b92e6a')}`,
            );
          }
        }
      } catch (e: any) {
        setPending(null);
        toast.error(e.message || e.response?.data?.detail || t('k_7b6e930c65'));
      }
    }, POLL_MS);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pending, onChanged, t]);

  /**
   * 逐用例结果：问句/契约/用例 id 由服务端 join 带回（结果表有意不冗余存）。
   * 筛选与分页同样下推：旧版一次拉全部再前端聚类，翻页/检索都无从谈起。
   */
  const loadResults = useCallback(async (runId: number) => {
    setResultLoading(true);
    try {
      const { data } = await client.get(`/eval/runs/${runId}/results`, {
        params: {
          state: resultState, keyword: resultKeyword.committed.trim() || undefined,
          page: resultPage, page_size: resultPageSize,
        },
      });
      if (!data || !Array.isArray(data.items)) {
        throw new Error(tr('k_408cd702ca'));
      }
      setResults(data.items as RunResult[]);
      setResultTotal(Number(data.total) || 0);
      setRunStats({
        total: Number(data.run_total) || 0,
        passed: Number(data.run_passed) || 0,
        failed: Number(data.run_failed) || 0,
      });
      if (data.items.length === 0 && resultPage > 1) setResultPage(resultPage - 1);
    } catch (e: any) {
      toast.error(e.response?.data?.detail || e.message || t('k_d37e6080b7'));
    } finally {
      setResultLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resultState, resultKeyword.committed, resultPage, resultPageSize, t]);

  useEffect(() => {
    if (detail) loadResults(detail.id);
  }, [detail, loadResults]);

  const openDetail = (run: EvalRun) => {
    // 每次打开重置抽屉筛选，不让上一次的“仅失败”静默影响这一条运行
    setResultState('all'); setResultPage(1); resultKeyword.clear();
    setResults([]); setResultTotal(0);
    setDetail(run);
  };

  const markStatus = async (r: RunResult, status: 'active' | 'known_defect' | 'retired') => {
    const caseId = Number(r.case_id || 0);
    if (!caseId) { toast.error(t('k_1b620ee5e2')); return; }
    if (status !== 'active' && !note.trim()) {
      toast.error(t('k_07f54d99d5'));
      return;
    }
    setBusy(true);
    try {
      await client.put(`/eval/cases/${caseId}`, {
        capability: r.capability || '', case_status: status, status_note: note.trim(),
      });
      toast.success(status === 'retired'
        ? t('k_f1848a866d')
        : status === 'known_defect' ? t('k_652c0d91e4') : t('k_87e49398c3'));
      setTriage(null); setNote('');
      setReload(n => n + 1);
      onChanged();
    } catch (e: any) {
      toast.error(e.response?.data?.detail || t('k_bdf3369bc6'));
    } finally {
      setBusy(false);
    }
  };

  const toCandidate = async (r: RunResult) => {
    setBusy(true);
    try {
      const { data } = await client.post('/evolution/candidates/from-eval-failure', {
        suite: r.suite, case_key: r.case_key, question: r.question || r.case_key,
        capability: r.capability || '', datasource_name: r.datasource_name || '',
        term: note.trim(), reason: r.reason || '',
      });
      toast.success(data.message || t('k_ade8754743'));
      setTriage(null); setNote('');
    } catch (e: any) {
      toast.error(e.response?.data?.detail || t('k_b037f93515'));
    } finally {
      setBusy(false);
    }
  };

  // TS 不会把 useState 变量的收窄带进事件回调（它是可变绑定），所以先拷到局部
  // const 再分支 —— 也顺便避开四个嵌套三元。
  const triageFooter = () => {
    const tg = triage;
    if (!tg) return null;
    if (tg.kind === 'candidate') {
      return (
        <>
          <Button variant="outline" disabled={busy}
            onClick={() => markStatus(tg.r, 'known_defect')}>
            {t('k_0056ea8368')}
          </Button>
          <Button onClick={() => toCandidate(tg.r)} disabled={busy}>
            {busy ? t('k_cf978c0252') : t('k_b3becf1ab6')}
          </Button>
        </>
      );
    }
    return (
      <>
        <Button variant="outline" disabled={busy} onClick={() => markStatus(tg.r, 'retired')}>
          {t('k_c36d0a2985')}
        </Button>
        <Button disabled={busy} onClick={() => markStatus(tg.r, 'known_defect')}>
          {t('k_0ceecdd99d')}
        </Button>
      </>
    );
  };
  // 用例索引已下沉到服务端 join（旧版靠全量 cases 在内存 join，分页后只剩当页）
  const clusters = useMemo(() => {
    const fails = results.filter(r => !r.passed);
    const m = new Map<string, RunResult[]>();
    for (const r of fails) {
      const k = clusterKey(r.reason);
      if (!m.has(k)) m.set(k, []);
      m.get(k)!.push(r);
    }
    return [...m.entries()].sort((a, b) => b[1].length - a[1].length);
  }, [results]);

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2 shrink-0">
        <Button size="sm" onClick={() => trigger('all', 'async')}>
          <Play className="h-3.5 w-3.5 mr-1" />{t('k_43785d9d8f')}
        </Button>
        <div className="w-px h-5 bg-border" />
        {suites.map(s => (
          <Button key={s.suite} size="sm"
            variant={SYNC_SUITES.includes(s.suite) ? 'default' : 'outline'}
            title={s.scope_note}
            onClick={() => trigger(s.suite, SYNC_SUITES.includes(s.suite) ? 'sync' : 'async')}>
            {s.label}
          </Button>
        ))}
        {pending && (
          <Badge variant="outline" className="text-[10px] animate-pulse">
            {t('k_6e9427fa76', { p0: Math.round(polls.current * POLL_MS / 1000) })}</Badge>
        )}
      </div>

      {/* 检索条件：全部下推服务端——历史运行上百条，翻不到不等于不存在 */}
      <div className="flex flex-wrap items-center gap-2 border rounded-md p-2 shrink-0">
        <Select value={suiteF || 'all'} onValueChange={v => { setSuiteF(v === 'all' ? '' : v); setPage(1); }}>
          <SelectTrigger className="w-[180px] h-8" aria-label={t('k_0e8e7b44a1')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_6338337c82')}</SelectItem>
            {suites.map(s => <SelectItem key={s.suite} value={s.suite}>{s.label}</SelectItem>)}
          </SelectContent>
        </Select>
        <Select value={statusF} onValueChange={v => { setStatusF(v); setPage(1); }}>
          <SelectTrigger className="w-[130px] h-8" aria-label={t('k_62e951a692')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_1a4c26d92d')}</SelectItem>
            {RUN_STATUS_OPTIONS.map(s => <SelectItem key={s} value={s}>{s}</SelectItem>)}
          </SelectContent>
        </Select>
        <Select value={triggerF} onValueChange={v => { setTriggerF(v); setPage(1); }}>
          <SelectTrigger className="w-[140px] h-8" aria-label={t('k_f67f1852d8')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_5718ebb5e1')}</SelectItem>
            {Object.entries(TRIGGER_LABEL).map(([k, label]) => (
              <SelectItem key={k} value={k}>{label}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={gateF} onValueChange={v => { setGateF(v); setPage(1); }}>
          <SelectTrigger className="w-[150px] h-8" aria-label={t('k_a0d14adcf1')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_439ba8133c')}</SelectItem>
            {Object.entries(GATE_VIEW_LABEL).map(([k, label]) => (
              <SelectItem key={k} value={k}>{label}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Input value={keyword.input} className="h-8 text-xs w-[220px]"
          onChange={e => keyword.setInput(e.target.value)}
          placeholder={t('k_9ce0b1a519')} />
        <span className="text-[11px] text-muted-foreground">{t('k_129528f2e1')}</span>
        <Input type="date" className="h-8 text-xs w-[150px]" value={dateFrom} aria-label={t('k_e8868af6eb')}
          onChange={e => { setDateFrom(e.target.value); setPage(1); }} />
        <span className="text-[11px] text-muted-foreground">~</span>
        <Input type="date" className="h-8 text-xs w-[150px]" value={dateTo} aria-label={t('k_f782779e8b')}
          onChange={e => { setDateTo(e.target.value); setPage(1); }} />
        <Badge variant="outline" className="text-[10px]">{t('k_1d961ef9b0', { p0: total })}</Badge>
        {hasFilter && (
          <Button variant="ghost" size="sm" className="h-7 text-xs" onClick={resetFilters}>{t('k_3d81345303')}</Button>
        )}
      </div>

      {/* 表体自滚 + 表头吸顶，分页条作为 flex 尾根留在滚动口外（§3.1） */}
      <div className="flex min-h-0 flex-1 flex-col border rounded-md overflow-hidden">
        <div className="relative min-h-0 flex-1 overflow-auto">
        <table className="w-full text-xs">
          <thead className="sticky top-0 z-10 bg-muted">
            <tr className="text-left">
              <th className="p-2">{t("k_0c3acd446f")}</th>
              <th className="p-2">{t("k_0e8e7b44a1")}</th>
              <th className="p-2">{t("k_27eccf9785")}</th>
              <th className="p-2">{t("k_62e951a692")}</th>
              <th className="p-2">{t("k_dcc4233255")}</th>
              <th className="p-2">{t("k_8dc159502e")}</th>
              <th className="p-2">{t("k_a0d14adcf1")}</th>
              <th className="p-2">{t("k_4384c934af")}</th>
              <th className="p-2">{t("k_754a8a2e2d")}</th>
              <th className="p-2">{t("k_89d282d2fa")}</th>
              <th className="p-2 w-[80px]">{t("k_f3ea6d345e")}</th>
            </tr>
          </thead>
          <tbody>
            {loading && runs.length === 0 && (
              <tr><td colSpan={11} className="p-4 text-center text-muted-foreground">{t('k_300ee3dee4')}</td></tr>
            )}
            {!loading && runs.length === 0 && (
              <tr><td colSpan={11} className="p-4 text-center text-muted-foreground">
                {hasFilter ? t('k_e953193d11') : t('k_920daa51ce')}
              </td></tr>
            )}
            {runs.map(r => (
              <tr key={r.id} className="border-t">
                <td className="p-2 text-muted-foreground" title={r.run_key}>#{r.id}</td>
                <td className="p-2">{SUITE_LABEL[r.suite] || r.suite}</td>
                <td className="p-2 text-muted-foreground">{TRIGGER_LABEL[r.trigger_type] || r.trigger_type}</td>
                <td className="p-2">
                  <Badge variant={r.status === 'done' ? 'default'
                    : r.status === 'failed' ? 'destructive' : 'outline'} className="text-[9px]">
                    {r.status}
                  </Badge>
                </td>
                <td className="p-2">{r.passed}/{r.total}</td>
                <td className="p-2">{pct(r.accuracy)}</td>
                <td className="p-2">
                  {r.status !== 'done' ? '—' : (
                    <Badge variant={r.floor_ok && r.baseline_ok ? 'secondary' : 'destructive'}
                      className="text-[9px]"
                      title={t('k_79edb84237', { p0: !!r.baseline_ok, p1: !!r.floor_ok })}>
                      {r.baseline_ok ? '' : t('k_c3cb48b69a')}{r.floor_ok ? '' : t('k_fed0373ed7', { p0: r.baseline_ok ? '' : '+ ' })}
                      {(r.baseline_ok && r.floor_ok) ? t('k_dcc4233255') : ''}
                    </Badge>
                  )}
                </td>
                <td className="p-2 text-muted-foreground text-[10px]">
                  {t('k_15275dcd9b', { p0: r.active_count ?? 0, p1: r.known_defect_count ?? 0, p2: r.retired_count ?? 0 })}
                </td>
                <td className="p-2 text-muted-foreground">{r.finished_at || '—'}</td>
                <td className="p-2 text-muted-foreground">{r.created_by || '—'}</td>
                <td className="p-2">
                  <Button variant="ghost" size="sm" className="h-6 px-1.5 text-[11px]" onClick={() => openDetail(r)}>
                    {t('k_0a2c91cec6')}
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        </div>
        {/* total 来自服务端 COUNT(*)：翻页翻的是全量，不是拉回来的那一屏 */}
        <PaginationBar
          className="shrink-0"
          page={page}
          pageSize={pageSize}
          total={total}
          busy={loading}
          onChange={(p: number) => setPage(p)}
          onPageSizeChange={(n: number) => { setPageSize(n); setPage(1); }}
        />
      </div>

      {/* 结果抽屉：不往下撑列表 */}
      {detail && (
        <div className="fixed inset-0 z-50 flex justify-end">
          <div className="absolute inset-0 bg-black/40" onClick={() => setDetail(null)} />
          <div className="relative w-full max-w-2xl h-full bg-background border-l overflow-y-auto">
            <div className="sticky top-0 bg-background border-b px-4 py-3 flex items-center gap-2 z-10">
              <b className="text-sm">{t('k_2fc8740c66', { p0: detail.id })}</b>
              <Badge variant="outline" className="text-[10px]">
                {SUITE_LABEL[detail.suite] || detail.suite}
              </Badge>
              <span className="text-xs text-muted-foreground">
                {detail.passed}/{detail.total} · {pct(detail.accuracy)}
              </span>
              <div className="flex-1" />
              <Button variant="ghost" size="sm" className="h-7" onClick={() => setDetail(null)}>
                <X className="h-3.5 w-3.5 mr-1" />{t('k_6c14bd7f6f')}
              </Button>
            </div>

            {resultLoading && <div className="p-4 text-xs text-muted-foreground">{t("k_300ee3dee4")}</div>}

            <div className="p-4 space-y-4">
              {/* 结果检索：筛选与分页同样下推；右侧常驻运行级分母，不让筛后条数冒充总数 */}
              <div className="flex flex-wrap items-center gap-2">
                <Select value={resultState} onValueChange={v => { setResultState(v); setResultPage(1); }}>
                  <SelectTrigger className="w-[120px] h-8" aria-label={t('k_62e951a692')}><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="all">{t('k_4b70d09646')}</SelectItem>
                    <SelectItem value="failed">{t('k_9ecd8b6190')}</SelectItem>
                    <SelectItem value="passed">{t('k_4fb5a23a42')}</SelectItem>
                  </SelectContent>
                </Select>
                <Input value={resultKeyword.input} className="h-8 text-xs w-[240px]"
                  onChange={e => resultKeyword.setInput(e.target.value)}
                  placeholder={t('k_8d22c1d165')} />
                <Badge variant="outline" className="text-[10px]">{t('k_1d961ef9b0', { p0: resultTotal })}</Badge>
                <span className="text-[11px] text-muted-foreground">
                  {t('k_9569731d6c', { p0: runStats.total, p1: runStats.failed })}
                </span>
              </div>

              {resultState !== 'passed' && results.some(r => !r.passed) && (
                <section className="space-y-2">
                  <h3 className="text-xs font-semibold">
                    {t('k_1a69118fdc', { p0: results.filter(r => !r.passed).length, p1: clusters.length })}</h3>
                  {clusters.map(([key, list]) => (
                    <div key={key} className="border rounded-md">
                      <div className="px-2.5 py-1.5 bg-muted/30 flex items-center gap-2">
                        <Badge variant="destructive" className="text-[10px]">{list.length}</Badge>
                        <span className="text-xs font-medium">{key}</span>
                      </div>
                      <div>
                        {list.map(r => (
                          <div key={r.case_key} className="px-2.5 py-2 border-t text-xs space-y-1">
                            <div className="flex items-center gap-2 flex-wrap">
                              <span className="font-mono text-[10px]" title={r.question}>
                                {r.case_key}
                              </span>
                              <span className="text-[10px] text-muted-foreground">
                                {capabilities.find(c => c.key === r.capability)?.label || r.capability || t('k_19edabbb93')}
                              </span>
                              {r.case_status === 'known_defect' && (
                                <Badge variant="outline" className="text-[9px] text-amber-600">{t("k_118cea0e7c")}</Badge>
                              )}
                              <div className="flex-1" />
                              <Button size="sm" variant="outline" className="h-6 text-[11px]"
                                onClick={() => { setTriage({ kind: 'candidate', r }); setNote(''); }}>
                                {t('k_b3becf1ab6')}
                              </Button>
                              <Button size="sm" variant="outline" className="h-6 text-[11px]"
                                onClick={() => { setTriage({ kind: 'status', r }); setNote(r.reason || ''); }}>
                                {t('k_fdf8a35641')}
                              </Button>
                            </div>
                            <div className="text-muted-foreground">{r.question || t('k_88bb233e8a')}</div>
                            {r.reason && <div className="text-destructive">{r.reason}</div>}
                            {Object.keys(r.sources || {}).length > 0 && (
                              <div className="text-[10px] text-muted-foreground">
                                {Object.entries(r.sources).map(([k, v]) => `${k}=${v}`).join(' · ')}
                              </div>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  ))}
                </section>
              )}

              {resultState !== 'failed' && (
                <section className="space-y-1.5">
                  <h3 className="text-xs font-semibold">{t('k_56fde26aa6', { p0: results.filter(r => r.passed).length })}</h3>
                  {results.filter(r => r.passed).map(r => (
                    <div key={r.case_key} className="text-[11px] flex items-center gap-2 border-b pb-1">
                      <span className="font-mono text-[10px]">{r.case_key}</span>
                      <span className="text-muted-foreground truncate">{r.question}</span>
                      {r.score != null && <span className="text-muted-foreground">{t('k_fbb9501e89', { p0: r.score })}</span>}
                      <span className="ml-auto text-muted-foreground">{r.duration_ms}ms</span>
                    </div>
                  ))}
                </section>
              )}

              {!resultLoading && results.length === 0 && (
                <div className="text-xs text-muted-foreground border rounded p-4 text-center">
                  {resultKeyword.committed.trim() || resultState !== 'all'
                    ? t('k_e953193d11') : t('k_920daa51ce')}
                </div>
              )}

              <PaginationBar
                page={resultPage}
                pageSize={resultPageSize}
                total={resultTotal}
                busy={resultLoading}
                onChange={(p: number) => setResultPage(p)}
                onPageSizeChange={(n: number) => { setResultPageSize(n); setResultPage(1); }}
                className="rounded-md"
              />
            </div>
          </div>
        </div>
      )}

      <Dialog open={!!triage} onOpenChange={(o) => { if (!o) { setTriage(null); setNote(''); } }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {triage?.kind === 'candidate'
                ? t('k_57d8782cf0', { p0: triage?.r.case_key })
                : t('k_48165c5443', { p0: triage?.r.case_key })}
            </DialogTitle>
          </DialogHeader>
          {triage && (
            <div className="space-y-2 text-sm">
              <div className="text-xs text-muted-foreground">
                {tr('k_1275eb8043')}{triage.r.question || t('k_88bb233e8a')}
              </div>
              {triage.r.reason && (
                <div className="text-xs text-destructive">{t('k_dd8653f437', { p0: triage.r.reason })}</div>
              )}
              {triage.kind === 'candidate' ? (
                <>
                  <Label className="block">{t("k_e03d438b86")}</Label>
                  <Textarea rows={2} value={note} onChange={e => setNote(e.target.value)}
                    placeholder={t('k_9d90351ef8')} />
                  <p className="text-[11px] text-muted-foreground">
                    {t('k_85f2cbab98')}
                  </p>
                </>
              ) : (
                <>
                  <Label className="block">{t("k_de9a5d4387")}</Label>
                  <Textarea rows={3} value={note} onChange={e => setNote(e.target.value)}
                    placeholder={t('k_1195daa372')} />
                  <p className="text-[11px] text-muted-foreground">
                    {t('k_931726a27c')}
                  </p>
                </>
              )}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => { setTriage(null); setNote(''); }}>{t("k_4d0b4688c7")}</Button>
            {triageFooter()}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
