// 任务描述编辑：这份报告「用最新数据重新生成 / 创建为定时任务」时 AI 实际拿到的那句话。
//
// 为什么单独一个弹窗而不是塞进「编辑报告」：正文不可在线编辑的报告（定时任务/分析来源产出）
// 同样需要改描述，混在一个弹窗里「保存」就会同时改两件不该一起改的东西。
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2 } from 'lucide-react';
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { updateReportQuestion } from '@/api/report';

interface Props {
  open: boolean;
  reportId: number;
  /** 当前登记的任务描述（打开时预填） */
  question: string;
  /** 归位说明：非空 = 登记值不是本轮原话，是按取数事实归位来的 */
  note?: string;
  onClose: () => void;
  /** 保存成功（含「过程未随描述改动」已告知）后回调，调用方负责刷新详情 */
  onSaved: () => void;
}

export default function ReportQuestionDialog({
  open, reportId, question, note, onClose, onSaved,
}: Props) {
  const { t } = useTranslation(['report', 'common']);
  const [value, setValue] = useState(question);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  /** 保存后的收尾态：过程是否仍按原描述固化（必须让用户看见，不能静默） */
  const [done, setDone] = useState<{ kept: boolean } | null>(null);

  useEffect(() => {
    if (open) { setValue(question); setError(''); setDone(null); }
  }, [open, question]);

  const save = async () => {
    const asked = value.trim();
    if (!asked) { setError(t('questionDialog.required')); return; }
    setSaving(true);
    setError('');
    try {
      const res = await updateReportQuestion(reportId, asked);
      setDone({ kept: !!res.process_kept });
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || t('questionDialog.saveFailed'));
    } finally {
      setSaving(false);
    }
  };

  const finish = () => { onSaved(); onClose(); };

  return (
    <Dialog open={open} onOpenChange={o => { if (!o) onClose(); }}>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle>{t('questionDialog.title')}</DialogTitle>
          <DialogDescription>{t('questionDialog.desc')}</DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="report-question">{t('questionDialog.label')}</Label>
            <Textarea id="report-question" data-testid="report-question-input"
              value={value} disabled={!!done || saving}
              onChange={e => setValue(e.target.value)}
              placeholder={t('questionDialog.placeholder')}
              className="min-h-[120px] text-sm" />
          </div>
          {note && !done && (
            <p data-testid="report-question-note" className="text-[11px] text-muted-foreground">
              {note}
            </p>
          )}
          {error && (
            <p role="alert" data-testid="report-question-error" className="text-xs text-destructive">
              {error}
            </p>
          )}
          {done && (
            <div data-testid="report-question-done"
              className="rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 space-y-1">
              <p className="text-xs font-medium">{t('questionDialog.saved')}</p>
              {done.kept && (
                <p className="text-[11px] text-muted-foreground">{t('questionDialog.processKept')}</p>
              )}
            </div>
          )}
        </div>
        <DialogFooter>
          {done ? (
            <Button onClick={finish} data-testid="report-question-finish">
              {t('questionDialog.done')}
            </Button>
          ) : (
            <>
              <Button variant="outline" onClick={onClose} disabled={saving}>
                {t('common:action.cancel')}
              </Button>
              <Button onClick={save} disabled={saving} data-testid="report-question-save">
                {saving
                  ? <><Loader2 className="h-4 w-4 mr-1 animate-spin" />{t('common:action.saving')}</>
                  : t('common:action.save')}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
