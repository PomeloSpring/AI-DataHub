/**
 * 发布前快照面板 —— 挂在「版本管理」弹窗里，与归档版本并列。
 *
 * 口径：
 * - 快照由 `publish_draft` 在**所有前置校验之后、save_draft 之前**自动留底（内容 = 发布前生效版），
 *   留底失败即发布失败（不静默跳过）；保留最近 `keep` 份，同指纹不重复插行。
 * - 回滚 = **以快照内容落新草案**（`save_draft_only(strict=False)`），不直写生效内容；
 *   生效仍需一次独立发布，因此回执里的 `warnings`/`destructive` 必须上屏 ——
 *   快照之后新增的对象/属性/关系会被移除，这是有损动作，不能只报「回滚成功」。
 * - 列表不含正文（正文可达百 KB），只给人判「该回哪一份」。
 */
import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { ScrollArea } from '@/components/ui/scroll-area';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import { toast } from '@/lib/toast';
import { AlertTriangle, History, Loader2, RefreshCw, Undo2 } from 'lucide-react';
import {
  ontologyApi,
  type OntologySnapshotRow,
  type SnapshotRollbackResult,
} from '@/api/ontology';

export interface ModelSnapshotsPanelProps {
  modelId: number;
  /** 是否可回滚（ontology:save + 非归档 + 非系统本体；系统本体可留底但不可回滚） */
  canEdit: boolean;
  /** 回滚已写入草案后回调：父层据此重拉草案状态并回到「变更对比」 */
  onRolledBack: () => void | Promise<void>;
}

function detailText(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (detail && typeof detail === 'object') {
    const msg = (detail as { message?: string }).message;
    if (msg) return msg;
  }
  return fallback;
}

function formatSize(bytes: number): string {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

export default function ModelSnapshotsPanel({
  modelId, canEdit, onRolledBack,
}: ModelSnapshotsPanelProps) {
  const { t } = useTranslation('ui');
  const [items, setItems] = useState<OntologySnapshotRow[]>([]);
  const [keep, setKeep] = useState(20);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [target, setTarget] = useState<OntologySnapshotRow | null>(null);
  const [rolling, setRolling] = useState(false);
  const [result, setResult] = useState<SnapshotRollbackResult | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const { data } = await ontologyApi.snapshots(modelId);
      setItems(Array.isArray(data?.items) ? data.items : []);
      setKeep(Number(data?.keep) || 20);
    } catch (e) {
      // 读不到快照清单必须显式报错 + 可重试：静默显示「暂无快照」会让人以为没有安全网
      setItems([]);
      setError(detailText(e, t('k_c7374da349')));
    } finally {
      setLoading(false);
    }
  }, [modelId, t]);

  useEffect(() => { void load(); }, [load]);

  const confirmRollback = async () => {
    if (!target || rolling) return;
    setRolling(true);
    try {
      const { data } = await ontologyApi.rollbackSnapshot(modelId, target.id);
      setResult(data);
      setTarget(null);
      toast.success(t('k_0dc5a29fc1'));
      await onRolledBack();
      await load();
    } catch (e) {
      toast.error(detailText(e, t('k_f5742fb4fa')));
    } finally {
      setRolling(false);
    }
  };

  return (
    <div className="space-y-2 border-t pt-3">
      <div className="flex items-center gap-2">
        <History className="h-3.5 w-3.5 text-muted-foreground" />
        <span className="text-sm font-medium">{t('k_bd1f04610f')}</span>
        <Badge variant="outline" className="text-[10px]">{items.length}</Badge>
        <div className="flex-1" />
        <Button size="sm" variant="ghost" className="h-7 text-xs" onClick={() => void load()} disabled={loading}>
          <RefreshCw className={`h-3 w-3 mr-1 ${loading ? 'animate-spin' : ''}`} />{t('k_e2d53a6d3a')}
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">{t('k_01d3a2aab8', { p0: keep })}</p>

      {error ? (
        <div className="flex items-center gap-2 rounded-lg border border-red-500/40 px-3 py-2 text-xs text-red-600">
          <AlertTriangle className="h-3.5 w-3.5" />
          <span className="flex-1">{error}</span>
          <Button size="sm" variant="outline" className="h-7 text-xs" onClick={() => void load()}>
            {t('k_e2d53a6d3a')}
          </Button>
        </div>
      ) : loading ? (
        <div className="py-4 text-center text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 mr-1 inline animate-spin" />{t('k_300ee3dee4')}
        </div>
      ) : items.length === 0 ? (
        <div className="py-4 text-center text-xs text-muted-foreground">{t('k_e0aba54266')}</div>
      ) : (
        <ScrollArea className="max-h-[26vh]">
          <div className="space-y-1.5 pr-2">
            {items.map((s) => (
              <div key={s.id}
                className="flex items-center justify-between gap-3 rounded-lg border border-border px-3 py-2">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="text-xs font-medium tabular-nums">
                      {String(s.created_at || '').slice(0, 19).replace('T', ' ')}
                    </span>
                    <span className="text-[11px] text-muted-foreground">
                      {t('k_fb667b3a8d', { p0: s.created_by || t('k_1622dc9b6b') })}
                    </span>
                  </div>
                  <div className="text-[11px] text-muted-foreground mt-0.5">
                    {t('k_013a59c4bf', { p0: s.object_count })}
                    {' · '}{formatSize(s.size_bytes)}
                    {' · '}
                    <span title={s.base_fingerprint} className="font-mono">
                      {String(s.base_fingerprint || '').slice(0, 8)}
                    </span>
                  </div>
                </div>
                {canEdit && (
                  <Button size="sm" variant="outline" className="h-7 text-xs flex-shrink-0"
                    onClick={() => setTarget(s)} disabled={rolling}>
                    <Undo2 className="h-3 w-3 mr-1" />{t('k_129b67e6c8')}
                  </Button>
                )}
              </div>
            ))}
          </div>
        </ScrollArea>
      )}

      {result && (
        <div className="rounded-lg border border-border p-3 space-y-2">
          <p className="text-xs font-medium text-green-600">{t('k_0dc5a29fc1')}</p>
          {result.destructive && (
            <div className="text-xs text-red-600 space-y-1">
              <p className="font-medium flex items-center gap-1">
                <AlertTriangle className="h-3.5 w-3.5" />{t('k_17825a61ab')}
              </p>
              <p>{t('k_dd6dce36ad')}</p>
            </div>
          )}
          {!!result.warnings?.length && (
            <ul className="list-disc pl-5 text-xs text-amber-700 space-y-0.5">
              {result.warnings.map((w, i) => <li key={i}>{w}</li>)}
            </ul>
          )}
          {!!result.note && <p className="text-[11px] text-muted-foreground">{result.note}</p>}
        </div>
      )}

      {/* 回滚二次确认：有损动作必须显式确认，并写明「只写草案、需再发布」 */}
      <Dialog open={!!target} onOpenChange={(v) => { if (!v && !rolling) setTarget(null); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('k_b8ea701911')}</DialogTitle>
          </DialogHeader>
          <div className="text-sm text-muted-foreground space-y-2">
            <p>{t('k_094355d028')}</p>
            {target && (
              <p className="text-xs">
                {String(target.created_at || '').slice(0, 19).replace('T', ' ')}
                {' · '}{t('k_013a59c4bf', { p0: target.object_count })}
              </p>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setTarget(null)} disabled={rolling}>
              {t('k_4d0b4688c7')}
            </Button>
            <Button onClick={() => void confirmRollback()} disabled={rolling}>
              {rolling
                ? <Loader2 className="h-4 w-4 mr-1 animate-spin" />
                : <Undo2 className="h-4 w-4 mr-1" />}
              {rolling ? t('k_672c05202a') : t('k_5ba840e261')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
