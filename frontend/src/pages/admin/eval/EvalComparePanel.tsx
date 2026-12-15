/**
 * 版本对比面板：把一次运行与指定/自动基线按 case_key 对齐。
 *
 * 关键点是**覆盖度流失要显式呈现**：基线里通过、现在用例被删/退役的条目会掉出
 * 分母，如果不列出来，"删难用例"就能把通过率刷上去。门禁里另有 min_cases 下界
 * 拦这个，这里负责让人看见具体是哪几条。
 *
 * 运行候选自带检索与分页：旧版直接吃壳层那 50 条运行（历史实测 276 条），
 * 想挑一个具体基线基本靠碰运气，挑不到就只能用「自动」。
 */
import { useCallback, useEffect, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select';
import PaginationBar, { DEFAULT_PAGE_SIZE } from '@/components/PaginationBar';
import { useKeywordFilter } from '@/hooks/useKeywordFilter';
import { toast } from '@/lib/toast';
import { GitCompare } from 'lucide-react';
import client from '@/api/client';
import { SUITE_LABEL, expectList, pct, type CompareResult, type EvalRun, type SuiteMeta } from './shared';
import { useTranslation } from 'react-i18next';
import { t as tr } from '@/i18n/runtime';

interface Props {
  suites: SuiteMeta[];
}

export default function EvalComparePanel({ suites }: Props) {
  const { t } = useTranslation('ui');
  const [base, setBase] = useState('');
  const [baseLabel, setBaseLabel] = useState('');
  const [cmp, setCmp] = useState<CompareResult | null>(null);
  const [target, setTarget] = useState<EvalRun | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<EvalRun[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [suiteF, setSuiteF] = useState('');
  const keyword = useKeywordFilter(() => setPage(1));

  const runLabel = (r: EvalRun) =>
    `${SUITE_LABEL[r.suite] || r.suite} #${r.id} · ${pct(r.accuracy)} · ${r.finished_at || r.created_at}`;

  const load = useCallback(async () => {
    try {
      const { data } = await client.get('/eval/runs', {
        params: {
          status: 'done', suite: suiteF || undefined,
          keyword: keyword.committed.trim() || undefined,
          page, page_size: pageSize,
        },
      });
      const items = expectList(data, tr('k_408cd702ca')) as EvalRun[];
      setDone(items);
      setTotal(Number(data.total) || 0);
      if (items.length === 0 && page > 1) setPage(page - 1);
    } catch (e: any) {
      toast.error(e.message || e.response?.data?.detail || t('k_21ad12cf48'));
    }
  }, [suiteF, keyword.committed, page, pageSize, t]);

  useEffect(() => { load(); }, [load]);

  const compare = async (run: EvalRun) => {
    setBusy(true);
    try {
      const { data } = await client.get(`/eval/runs/${run.id}/compare`, {
        params: base ? { baseline_id: base } : {},
      });
      setCmp(data);
      setTarget(run);
    } catch (e: any) {
      toast.error(e.response?.data?.detail || t('k_e68c2700e5'));
    } finally {
      setBusy(false);
    }
  };

  return (
    // 有界列：候选清单与对比结果各自滚，分页条始终跟在候选区后面（§3.1）
    <div className="flex min-h-0 flex-1 flex-col gap-3 border rounded-md p-3">
      <div className="flex items-center gap-2 shrink-0">
        <GitCompare className="h-4 w-4" />
        <b className="text-sm">{t('k_d5fd0c0184')}</b>
      </div>

      {/* 运行候选检索：服务端筛 done 运行 + 分页，挑基线不再靠一屏 50 条 */}
      <div className="flex items-center gap-2 flex-wrap shrink-0">
        <Select value={suiteF || 'all'} onValueChange={v => { setSuiteF(v === 'all' ? '' : v); setPage(1); }}>
          <SelectTrigger className="w-[180px] h-8" aria-label={t('k_0e8e7b44a1')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_6338337c82')}</SelectItem>
            {suites.map(s => <SelectItem key={s.suite} value={s.suite}>{s.label}</SelectItem>)}
          </SelectContent>
        </Select>
        <Input value={keyword.input} className="h-8 text-xs w-[220px]"
          onChange={e => keyword.setInput(e.target.value)}
          placeholder={t('k_9ce0b1a519')} />
        <Badge variant="outline" className="text-[10px]">{t('k_1d961ef9b0', { p0: total })}</Badge>
        {(suiteF || keyword.committed.trim() || page > 1) && (
          <Button variant="ghost" size="sm" className="h-7 text-xs"
            onClick={() => { setSuiteF(''); keyword.clear(); setPage(1); }}>{t('k_3d81345303')}</Button>
        )}
      </div>

      <div className="flex items-center gap-2 flex-wrap shrink-0">
        <Label className="text-xs">{t("k_cbe8264081")}</Label>
        <Select value={base || 'auto'} onValueChange={v => {
          if (v === 'auto') { setBase(''); setBaseLabel(''); return; }
          const picked = done.find(r => String(r.id) === v);
          setBase(v);
          setBaseLabel(picked ? runLabel(picked) : `#${v}`);
        }}>
          <SelectTrigger className="w-[280px] h-8 text-xs">
            <SelectValue placeholder={t("k_190d749cfd")} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="auto">{t("k_190d749cfd")}</SelectItem>
            {/* 已选基线不在当页时仍要显式回显，否则换页后下拉看上去被清空了 */}
            {base && !done.some(r => String(r.id) === base) && (
              <SelectItem value={base}>{baseLabel || `#${base}`}</SelectItem>
            )}
            {done.map(r => (
              <SelectItem key={r.id} value={String(r.id)}>{runLabel(r)}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <span className="text-[11px] text-muted-foreground">
          {t('k_34685b9633')}
        </span>
      </div>

      <div className="text-xs font-medium shrink-0">{t('k_ba124803e1')}</div>
      {done.length === 0 ? (
        <div className="text-xs text-muted-foreground border rounded p-3 text-center shrink-0">
          {t('k_305683342f')}
        </div>
      ) : (
        <div className="relative shrink-0 max-h-[150px] overflow-auto flex flex-wrap gap-1 content-start">
          {done.map(r => (
            <Button key={r.id} size="sm" variant="outline" className="h-6 text-[10px]"
              disabled={busy} onClick={() => compare(r)}>
              {SUITE_LABEL[r.suite] || r.suite} #{r.id}（{pct(r.accuracy)}）
            </Button>
          ))}
        </div>
      )}
      <PaginationBar
        page={page}
        pageSize={pageSize}
        total={total}
        onChange={(p: number) => setPage(p)}
        onPageSizeChange={(n: number) => { setPageSize(n); setPage(1); }}
        className="shrink-0 rounded-md"
      />

      {cmp && (
        <div className="relative min-h-0 flex-1 overflow-auto border rounded-md p-2.5 space-y-1.5">
          <div className={`text-sm font-medium ${cmp.baseline_ok ? 'text-green-600' : 'text-destructive'}`}>
            {cmp.verdict}
          </div>
          <div className="text-xs text-muted-foreground">
            {target ? `${SUITE_LABEL[target.suite] || target.suite} #${target.id}` : t('k_2fc8740c66', { p0: cmp.run_id })}
            {' ← '}{tr('k_b2951c566f')}{cmp.baseline_run_id ?? t('k_72077749f7')}
            {'　'}{tr('k_8dc159502e')}{' '}{pct(cmp.baseline_accuracy)} → {pct(cmp.current_accuracy)}
          </div>
          {Object.keys(cmp.regression || {}).length > 0 && (
            <div className="text-xs">
              <b className="text-destructive">{t("k_b80458fb6d")}</b>
              {Object.entries(cmp.regression).map(([k, v]) => (
                <div key={k} className="pl-2 text-destructive">
                  {k}：{v.from} → {v.to}（{v.reason}）
                </div>
              ))}
            </div>
          )}
          {cmp.coverage_loss?.length > 0 && (
            <div className="text-xs text-amber-600">
              {tr('k_611a6fc84c')}{cmp.coverage_loss.join('、')}
              <div className="text-[10px] text-muted-foreground">
                {t('k_36e3055709')}
              </div>
            </div>
          )}
          {cmp.fixed?.length > 0 && (
            <div className="text-xs text-green-600">{t('k_19953cd520', { p0: cmp.fixed.join('、') })}</div>
          )}
          {cmp.new?.length > 0 && (
            <div className="text-xs text-muted-foreground">{t('k_8357130b63', { p0: cmp.new.join('、') })}</div>
          )}
          {cmp.removed?.length ? (
            <div className="text-xs text-muted-foreground">
              {tr('k_7a8a61ab9d')}{cmp.removed.join('、')}
              <Badge variant="outline" className="ml-1 text-[9px]">{t("k_bac41fb627")}</Badge>
            </div>
          ) : null}
        </div>
      )}
    </div>
  );
}
