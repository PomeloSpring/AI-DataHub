// 口径变更说明：这份报告的可重复执行参数被属主确认/换算过（时间区间、站点、条数、过滤取值）。
//
// 为什么必须显示：口径变过不能静默（no-silent-degradation）。报告正文里写的是上一版的口径行，
// 用户看到「截至 11 月 17 日」时需要知道登记口径已经换成滚动窗口、原来那句是什么。
import { useTranslation } from 'react-i18next';
import type { ReportOrigin } from '@/api/report';

export default function ReportCaliberNote({ origin }: { origin?: ReportOrigin | null }) {
  const { t } = useTranslation(['report']);
  const note = origin?.variables_note || '';
  const original = origin?.question_original || '';
  if (!note && !original) return null;
  return (
    <div className="rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 space-y-1"
      data-testid="report-caliber-note">
      <p className="text-xs font-medium">{t('caliberNote.title')}</p>
      {note && (
        <p className="text-[11px] text-muted-foreground" data-testid="report-caliber-note-text">
          {note}
        </p>
      )}
      {original && (
        <p className="text-[11px] text-muted-foreground" data-testid="report-caliber-note-original">
          {t('caliberNote.original', { original })}
        </p>
      )}
    </div>
  );
}
