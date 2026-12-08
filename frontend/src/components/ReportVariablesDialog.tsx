// 可变量确认弹窗：固化/重跑前把写死的参数摆给属主选（报告中心两个入口共用）。
//
// 清单来自服务端 `GET /reports/{id}/variables`（与重跑/建任务同一份判据）；
// 服务端 409 回的清单也可以直接塞进来（`variables` prop），不必再拉一次。
//
// 拉不到清单**不静默继续**：缺了必须确认的项就点下去只会拿到一个必拒的 409，
// 所以这里显式报错并给重试。
import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import ReportCaliberNote from '@/components/ReportCaliberNote';
import ReportVariablesFields, {
  buildChoices, initialRows, pendingIds, type VariableRows,
} from '@/components/ReportVariablesFields';
import {
  getReportVariables, type ReportOrigin, type ReportVariable, type VariableChoices,
} from '@/api/report';

export default function ReportVariablesDialog({ open, reportId, variables, origin, onClose, onConfirm }: {
  open: boolean;
  reportId: number;
  /** 服务端 409 回的清单（给了就不再拉）；不给则自己拉 */
  variables?: ReportVariable[] | null;
  /** 报告登记的来源：口径变更说明（variables_note / question_original）要显示出来 */
  origin?: ReportOrigin | null;
  onClose: () => void;
  onConfirm: (choices: VariableChoices) => void;
}) {
  const { t } = useTranslation(['report', 'common']);
  const [list, setList] = useState<ReportVariable[]>([]);
  const [rows, setRows] = useState<VariableRows>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (!reportId) return;
    setLoading(true);
    setError('');
    try {
      const res = await getReportVariables(reportId);
      setList(res.variables);
      setRows(initialRows(res.variables));
    } catch (e: any) {
      setError(e?.response?.data?.detail || t('variables.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [reportId, t]);

  useEffect(() => {
    if (!open) return;
    if (variables && variables.length) {
      setList(variables);
      setRows(initialRows(variables));
      setError('');
      return;
    }
    void load();
  }, [open, variables, load]);

  const pending = pendingIds(list, rows);

  return (
    <Dialog open={open} onOpenChange={o => { if (!o) onClose(); }}>
      <DialogContent className="max-w-xl max-h-[80vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t('variables.title')}</DialogTitle>
          <DialogDescription>{t('variables.desc')}</DialogDescription>
        </DialogHeader>

        {loading && (
          <p className="text-xs text-muted-foreground">{t('common:state.loading')}</p>
        )}
        {error && (
          <div className="space-y-2" data-testid="variables-load-error">
            <p className="text-xs text-destructive">{error}</p>
            <Button variant="outline" size="sm" onClick={() => void load()}>
              {t('common:action.retry')}
            </Button>
          </div>
        )}
        {!loading && !error && !list.length && (
          <p className="text-xs text-muted-foreground">{t('variables.none')}</p>
        )}
        {!loading && !error && list.length > 0 && (
          <ReportVariablesFields variables={list} rows={rows} onChange={setRows} />
        )}
        {/* 口径变过必须看得见：上次确认/换算的结果与原句都在这里 */}
        <ReportCaliberNote origin={origin} />

        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{t('common:action.cancel')}</Button>
          <Button
            data-testid="variables-confirm"
            disabled={loading || !!error || pending.length > 0}
            onClick={() => onConfirm(buildChoices(list, rows))}
          >
            {pending.length > 0
              ? t('variables.pendingCount', { count: pending.length })
              : t('variables.confirm')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
