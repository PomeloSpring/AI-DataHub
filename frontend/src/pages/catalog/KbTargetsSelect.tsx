/**
 * 模型级「同步目标知识库」多选配置（P5）。
 *
 * 背景：此前本体→QMind 同步目标只能跟着全局 sync_ontology 库走（业务/系统本体全挤进同一个
 * 系统知识库）。现改为模型级可配置多选：勾选若干已启用的 QMind 知识库，发布后自动同步到所选
 * 多个库；不选（空）时沿用全局默认路由，存量模型行为不变。
 *
 * 口径：
 *   · 治理动作按 kb:manage 裁决（无权限不渲染，避免“看得见点不动”的 403 按钮）；
 *   · 选项来自 GET kb-sync-options（active qmind + 真实 notebook），显示 name、value 用 id；
 *   · 清单加载失败显式报错 + 可重试，不装成“没有库”（no-silent-degradation）；
 *   · 已绑但已不可用的库（被删/停用/非 qmind）仍列出并标「不可用」，用户可取消勾选移除；
 *   · 保存成功才关闭并回报新值；失败原样外显（不静默回滚）。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { ontologyApi } from '@/api/ontology';
import { Button } from '@/components/ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { Database, Loader2, RefreshCw } from 'lucide-react';
import { toast } from '@/lib/toast';
import { hasPerm } from '@/stores/permissionStore';
import { useTranslation } from 'react-i18next';

type KbOption = { id: number; name: string };

export default function KbTargetsSelect({ modelId, kbIds, onSaved, className }: {
  modelId: number;
  /** 当前模型已配置的同步目标（空/缺省 = 沿用全局默认路由） */
  kbIds?: number[];
  /** 保存后回调（调用方据此重取模型与状态徽章） */
  onSaved?: (next: number[]) => void | Promise<void>;
  className?: string;
}) {
  const { t } = useTranslation('ui');
  const canManage = hasPerm('kb:manage');
  const bound = useMemo(
    () => (Array.isArray(kbIds) ? kbIds.filter((x) => Number.isInteger(x) && x > 0) : []),
    [kbIds]);
  const [options, setOptions] = useState<KbOption[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState<number[]>([]);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');

  const loadOptions = useCallback(() => {
    if (!canManage) return;
    setLoading(true);
    setLoadFailed(false);
    ontologyApi.kbSyncOptions()
      .then(({ data }) => setOptions(Array.isArray(data?.items) ? data.items : []))
      .catch(() => { setOptions([]); setLoadFailed(true); })
      .finally(() => setLoading(false));
  }, [canManage]);

  useEffect(() => { loadOptions(); }, [loadOptions]);
  // 切模型时收起并清掉未保存的编辑态，不把 A 模型的选择带到 B 模型
  useEffect(() => { setOpen(false); setPending([]); setSaveError(''); }, [modelId]);
  // 每次打开以当前模型已存配置为基线
  useEffect(() => { if (open) { setPending(bound); setSaveError(''); } }, [open, bound]);

  /** 待选清单 = 可选库 ∪ 已绑/已选但不在可选清单里的库（后者标不可用，可取消勾选移除） */
  const rows = useMemo(() => {
    const known = new Set(options.map((o) => o.id));
    const extra = Array.from(new Set(
      [...bound, ...pending].filter((id) => !known.has(id))));
    return [
      ...options.map((o) => ({ id: o.id, name: o.name, unavailable: false })),
      ...extra.map((id) => ({ id, name: '', unavailable: true })),
    ];
  }, [options, bound, pending]);

  const display = useMemo(() => {
    if (!bound.length) return t('ontologyKbTargetsDefault');
    if (loading && !options.length) return t('ontologyKbTargetsCount', { p0: bound.length });
    return bound.map((id) => options.find((o) => o.id === id)?.name
      || t('ontologyKbTargetsUnavailable')).join(' / ');
  }, [bound, options, loading, t]);

  if (!canManage) return null;

  const toggle = (id: number) => {
    setSaveError('');
    setPending((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]));
  };

  const save = async (next: number[]) => {
    setSaving(true);
    setSaveError('');
    try {
      const { data } = await ontologyApi.setKbTargets(modelId, next);
      const saved = Array.isArray(data?.kb_ids) ? data.kb_ids : next;
      const names = (data?.target_names || []).join(' / ');
      if (saved.length) {
        toast.success(t('ontologyKbTargetsSaved', { p0: names || saved.length }));
      } else {
        toast.success(t('ontologyKbTargetsSavedDefault'));
      }
      setOpen(false);
      await onSaved?.(saved);
    } catch (e: any) {
      // 校验/写库失败原样外显（不静默回滚成旧配置）
      setSaveError(String(e?.response?.data?.detail || e?.message || t('ontologyKbTargetsSaveFailed')));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button size="sm" variant="outline" className={className}
          title={t('ontologyKbTargetsHint')}
          aria-label={t('ontologyKbTargetsLabel')}>
          <Database className="h-3.5 w-3.5 mr-1" />
          <span className="max-w-[12rem] truncate">
            {t('ontologyKbTargetsLabel')}：{display}
          </span>
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80 p-3 space-y-2">
        <p className="text-xs text-muted-foreground">{t('ontologyKbTargetsHint')}</p>
        {loading ? (
          <div className="flex items-center gap-2 py-2 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />{t('ontologyKbTargetsLoading')}
          </div>
        ) : loadFailed ? (
          <div className="space-y-2 py-1">
            <p className="text-xs text-destructive">{t('ontologyKbTargetsLoadFailed')}</p>
            <Button size="sm" variant="outline" className="h-7 text-xs" onClick={loadOptions}>
              <RefreshCw className="h-3 w-3 mr-1" />{t('ontologyKbTargetsRetry')}
            </Button>
          </div>
        ) : rows.length === 0 ? (
          <p className="py-2 text-xs text-muted-foreground">{t('ontologyKbTargetsEmpty')}</p>
        ) : (
          <div className="max-h-60 overflow-y-auto space-y-1">
            {rows.map((r) => (
              <label key={r.id}
                className="flex items-center gap-2 rounded px-1.5 py-1 text-sm hover:bg-accent/50 cursor-pointer"
                title={r.unavailable ? `ID: ${r.id}` : undefined}>
                <input type="checkbox" className="h-3.5 w-3.5"
                  checked={pending.includes(r.id)}
                  onChange={() => toggle(r.id)} />
                <span className="truncate">
                  {r.unavailable ? t('ontologyKbTargetsUnavailable') : r.name}
                </span>
                {r.unavailable && (
                  <span className="ml-auto text-[11px] text-amber-600">
                    {t('ontologyKbTargetsUnavailableHint')}
                  </span>
                )}
              </label>
            ))}
          </div>
        )}
        {saveError && <p className="text-xs text-destructive">{saveError}</p>}
        <div className="flex items-center justify-end gap-2 pt-1">
          <Button size="sm" variant="outline" className="h-7 text-xs"
            disabled={saving || !bound.length}
            onClick={() => save([])}>
            {t('ontologyKbTargetsResetDefault')}
          </Button>
          <Button size="sm" className="h-7 text-xs"
            disabled={saving || loading || loadFailed}
            onClick={() => save(pending)}>
            {saving && <Loader2 className="h-3 w-3 mr-1 animate-spin" />}
            {t('ontologyKbTargetsSave')}
          </Button>
        </div>
      </PopoverContent>
    </Popover>
  );
}
