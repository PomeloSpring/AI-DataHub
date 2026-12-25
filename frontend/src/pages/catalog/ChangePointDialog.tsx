/**
 * 变更点提交对话框 —— 对象级 / 文档级**局部合并**，只落草案。
 *
 * 为什么需要它（与既有「对象编辑面板」并存，不替代）：
 * - 既有面板是**整份 canonical doc 提交**（`PUT /models/{id}/draft`），写入口必须先切到草案视图，
 *   否则会顶掉 AS-BOT/他人已写的草案；本通道由服务端按业务名局部合并，未提交的字段/属性/关系
 *   一律保留，因此在生效版视图下也能安全提交。
 * - 带**对象级乐观锁**：读片段拿 `fingerprint` → 提交原样回传；不一致时服务端只拒该对象（409）
 *   并回显最新内容，页面给「载入最新内容」重试，而不是把整份模型卷进冲突。
 * - 写入口即回 `warnings` / `destructive`：「发布会不会被阻断」在提交当场上屏，不等发布才报。
 *
 * 口径纪律：
 * - 别名**只能追加**（服务端 `patch_object` 对 aliases 取并集），页面照实说，不做一个删不掉的输入框；
 * - 已有属性/关系的**身份字段只读**（属性按业务名、关系按 `type→target` 合并，改名等于新增一条
 *   并留下旧的），只放开非身份字段与「点名删除」；
 * - 删除必须显式标记 → `remove_properties` / `remove_links`，服务端据此写 `_declared_removals`，
 *   发布护栏才能区分「人点名要删」与「顺手抹掉」；
 * - 物理列优先用列元数据候选选择框（ui-resource-display §2）；拿不到候选时显式说明原因并退回
 *   自由输入（例外②：无清单可枚举），留空则交服务端按业务名解析，解析不到会报错而不是猜；
 * - 关系目标可选**其他生效模型的对象**（两个系统各自建模、不合并）：这类关系服务端推不出
 *   单跳 join，属图关系而非 SQL 链 —— 界面不再给「目标对象属性名」输入框（填了也不会落 join，
 *   等于假成功），改为要求把衔接键与分步取数口径写进关系描述（描述才会上云给模型看）。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Badge } from '@/components/ui/badge';
import { ScrollArea } from '@/components/ui/scroll-area';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import {
  Select, SelectContent, SelectGroup, SelectItem, SelectLabel, SelectTrigger, SelectValue,
} from '@/components/ui/select';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { toast } from '@/lib/toast';
import { AlertTriangle, Info, Loader2, Plus, RefreshCw } from 'lucide-react';
import { useExternalObjects } from '@/hooks/useExternalObjects';
import {
  ontologyApi,
  type ModelScalarsPatchResult,
  type ObjectColumnOption,
  type ObjectFragment,
  type ObjectPatchResult,
} from '@/api/ontology';

interface PropRow {
  name: string;
  column: string;
  type: string;
  /** 服务端已有（身份字段只读）还是本次新增 */
  isNew: boolean;
  /** 非身份字段被改过（只有 dirty 的已有行才进 patch，避免给存量属性凭空补 name 造成假 delta） */
  dirty: boolean;
  /** 已点名删除（进 remove_properties） */
  marked: boolean;
}

interface LinkRow {
  type: string;
  target: string;
  /** 仅新增关系可填：目标对象业务属性名，服务端据此推导 join（输入提示，不落库） */
  joinOn: string;
  /** 关系的业务说明（跨系统关系靠它写衔接键与分步取数口径；上云只渲染这一段） */
  description: string;
  /** 载入时的说明原值：已有关系只在说明被改过时才进 patch（不给存量关系造假 delta） */
  descOrig: string;
  isNew: boolean;
  dirty: boolean;
  marked: boolean;
}

interface ConflictState {
  message: string;
  currentFingerprint: string;
  latest: Record<string, unknown> | null;
}

export interface ChangePointDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  modelId: number;
  modelKind?: string;
  /** 是否持有 ontology:save（父层按权限码裁决；无码不渲染入口，避免点了必 403 的死按钮） */
  canEdit: boolean;
  /** 对象清单：选项显示 display_name、value 用 key（ui-resource-display §1/§2） */
  objects: { key: string; display_name?: string }[];
  /** 提交成功（含 unchanged）后回调：父层据此重拉草案状态 */
  onSubmitted: () => void | Promise<void>;
}

/** 服务端 detail 可能是字符串或对象（409 冲突回的是 dict），统一取可读文案。 */
function detailText(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (detail && typeof detail === 'object') {
    const msg = (detail as { message?: string }).message;
    if (msg) return msg;
  }
  return fallback;
}

export default function ChangePointDialog({
  open, onOpenChange, modelId, modelKind, canEdit, objects, onSubmitted,
}: ChangePointDialogProps) {
  const { t } = useTranslation('ui');
  const [tab, setTab] = useState<'object' | 'doc'>('object');

  // ── 对象页签 ──
  const [objectKey, setObjectKey] = useState('');
  const [fragment, setFragment] = useState<ObjectFragment | null>(null);
  const [fingerprint, setFingerprint] = useState('');
  const [fragLoading, setFragLoading] = useState(false);
  const [fragError, setFragError] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [description, setDescription] = useState('');
  const [primaryTable, setPrimaryTable] = useState('');
  const [aliasInput, setAliasInput] = useState('');
  const [props, setProps] = useState<PropRow[]>([]);
  const [links, setLinks] = useState<LinkRow[]>([]);
  const [columns, setColumns] = useState<ObjectColumnOption[]>([]);
  const [columnsNote, setColumnsNote] = useState('');
  const [conflict, setConflict] = useState<ConflictState | null>(null);
  const [objResult, setObjResult] = useState<ObjectPatchResult | null>(null);

  // ── 文档信息页签 ──
  const [modelName, setModelName] = useState('');
  const [domain, setDomain] = useState('');
  const [docDescription, setDocDescription] = useState('');
  const [sourcesText, setSourcesText] = useState('');
  const [docBase, setDocBase] = useState<{ name: string; domain: string; description: string; sources: string[] }>(
    { name: '', domain: '', description: '', sources: [] });
  const [docLoading, setDocLoading] = useState(false);
  const [docResult, setDocResult] = useState<ModelScalarsPatchResult | null>(null);

  const [submitting, setSubmitting] = useState(false);

  const systemReadOnly = modelKind === 'system';
  /** 跨系统关系的目标候选（其他生效模型对象）：与建模体检、对象检查器共用同一份判定 */
  const cross = useExternalObjects(modelId);
  const objectOptions = useMemo(
    () => objects.filter((o) => !!o.key)
      .map((o) => ({ key: o.key, name: o.display_name || o.key }))
      .sort((a, b) => a.name.localeCompare(b.name)),
    [objects]);
  const targetOptions = useMemo(
    () => objectOptions.filter((o) => o.key !== objectKey),
    [objectOptions, objectKey]);
  const ownKeySet = useMemo(
    () => new Set(objectOptions.map((o) => String(o.key).toLowerCase())),
    [objectOptions]);
  const crossOptions = useMemo(
    () => cross.items.filter((e) => String(e.key).toLowerCase() !== String(objectKey).toLowerCase()
      && !ownKeySet.has(String(e.key).toLowerCase())),
    [cross.items, objectKey, ownKeySet]);
  const nameOf = useCallback(
    (key: string) => {
      const own = objectOptions.find((o) => o.key === key);
      if (own) return own.name;
      // 跨系统目标显示「业务名（模型名）」，不退回裸 key（ui-resource-display §1）
      return cross.nameOf(key);
    },
    [objectOptions, cross]);

  const loadColumns = useCallback(async (key: string, table: string) => {
    if (!key) { setColumns([]); setColumnsNote(''); return; }
    try {
      const { data } = await ontologyApi.objectColumns(modelId, key, table);
      setColumns(Array.isArray(data?.columns) ? data.columns : []);
      // 拿不到候选时服务端给可读原因：必须上屏，不能让页面假装“有候选”或静默空白
      setColumnsNote(String(data?.note || ''));
    } catch (e) {
      setColumns([]);
      setColumnsNote(detailText(e, t('k_866b795eae')));
    }
  }, [modelId, t]);

  const loadFragment = useCallback(async (key: string, opts?: { keepResult?: boolean }) => {
    if (!key) { setFragment(null); setFingerprint(''); return; }
    setFragLoading(true);
    setFragError('');
    setConflict(null);
    if (!opts?.keepResult) setObjResult(null);
    try {
      const { data } = await ontologyApi.objectFragment(modelId, key);
      const o = data.object || {};
      setFragment(data);
      setFingerprint(String(data.fingerprint || ''));
      setDisplayName(String(o.display_name || ''));
      setDescription(String(o.description || ''));
      setPrimaryTable(String(o.primary_table || ''));
      setAliasInput('');
      setProps((o.properties || []).map((p) => ({
        name: String(p.name || ''),
        column: String(p.column || ''),
        type: String(p.type || ''),
        isNew: false, dirty: false, marked: false,
      })));
      setLinks((o.links || []).map((l) => ({
        type: String(l.type || ''),
        target: String(l.target || ''),
        joinOn: '',
        description: String(l.description || ''),
        descOrig: String(l.description || ''),
        isNew: false, dirty: false, marked: false,
      })));
      void loadColumns(key, String(o.primary_table || ''));
    } catch (e) {
      setFragment(null);
      setFingerprint('');
      setFragError(detailText(e, t('k_866b795eae')));
    } finally {
      setFragLoading(false);
    }
  }, [modelId, t, loadColumns]);

  // 打开即选第一个对象（对象清单为空时页面给「没有可编辑的对象」）
  useEffect(() => {
    if (!open) return;
    setTab('object');
    setObjResult(null);
    setDocResult(null);
    setConflict(null);
    const first = objectOptions[0]?.key || '';
    setObjectKey(first);
    void loadFragment(first);
  }, [open, modelId]);   // eslint-disable-line react-hooks/exhaustive-deps

  // 文档信息页签：顶层标量的 base 必须与提交侧同源（**有草案优先草案**），
  // 直接读 /draft/content 取服务端那一份，不拿父层手里可能停在生效版的正文当基线。
  useEffect(() => {
    if (!open || systemReadOnly) return;
    let cancelled = false;
    setDocLoading(true);
    ontologyApi.getDraftContent(modelId)
      .then(({ data }) => {
        if (cancelled) return;
        const raw = (data.has_draft ? data.draft_json_content : data.effective_json_content) || '{}';
        let doc: Record<string, unknown> = {};
        try { doc = JSON.parse(raw) || {}; } catch { doc = {}; }
        const src = Array.isArray(doc.sources) ? doc.sources.map((s) => String(s)) : [];
        // 模型名是模型行元数据（不在 doc 里）：基线取服务端回的名称，不拿父层旧缓存
        setModelName(String(data.name || ''));
        setDomain(String(doc.domain || ''));
        setDocDescription(String(doc.description || ''));
        setSourcesText(src.join('\n'));
        setDocBase({
          name: String(data.name || ''),
          domain: String(doc.domain || ''),
          description: String(doc.description || ''),
          sources: src,
        });
      })
      .catch((e) => { if (!cancelled) toast.error(detailText(e, t('k_866b795eae'))); })
      .finally(() => { if (!cancelled) setDocLoading(false); });
    return () => { cancelled = true; };
  }, [open, modelId, systemReadOnly, t]);

  const pickObject = (key: string) => {
    setObjectKey(key);
    void loadFragment(key);
  };

  const updateProp = (i: number, patch: Partial<PropRow>) =>
    setProps((prev) => prev.map((r, idx) => (idx === i ? { ...r, ...patch } : r)));
  const updateLink = (i: number, patch: Partial<LinkRow>) =>
    setLinks((prev) => prev.map((r, idx) => (idx === i ? { ...r, ...patch } : r)));

  const addProp = () => setProps((prev) => [...prev, {
    name: '', column: '', type: '', isNew: true, dirty: true, marked: false,
  }]);
  const addLink = () => setLinks((prev) => [...prev, {
    type: '', target: '', joinOn: '', description: '', descOrig: '',
    isNew: true, dirty: true, marked: false,
  }]);

  /** 某行的物理列候选：存量列若不在元数据候选里必须补一条，否则选择框会把当前值显示成空。 */
  const columnOptionsFor = (row: PropRow) => {
    const base = columns.map((c) => ({
      value: c.name,
      label: c.comment ? `${c.comment}（${c.name}）` : c.name,
    }));
    if (row.column && !columns.some((c) => c.name === row.column)) {
      return [{ value: row.column, label: row.column }, ...base];
    }
    return base;
  };

  const submitObject = async () => {
    if (!objectKey || submitting) return;
    const base = (fragment?.object || {}) as {
      display_name?: string; description?: string; primary_table?: string;
    };
    const patch: Record<string, unknown> = {};
    // 标量：只提交改过的（未提交字段服务端保留；清空显示名/主表由服务端显式拒，不静默）
    if (displayName.trim() !== String(base.display_name || '')) patch.display_name = displayName;
    if (description.trim() !== String(base.description || '')) patch.description = description;
    if (primaryTable.trim() !== String(base.primary_table || '')) patch.primary_table = primaryTable;
    const addAliases = aliasInput.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    if (addAliases.length) patch.aliases = addAliases;

    const payloadProps = props
      .filter((r) => !r.marked && (r.isNew || r.dirty))
      // 全空的新增行是「还没填的占位」，不进提交（不是失败被掩盖，是没有值可提交）
      .filter((r) => r.name.trim() || r.column.trim() || r.type.trim())
      .map((r) => {
        const p: Record<string, unknown> = { name: r.name.trim() };
        if (r.isNew) {
          if (r.column.trim()) p.column = r.column.trim();   // 留空 = 交服务端按业务名解析
          if (r.type.trim()) p.type = r.type.trim();
        } else {
          // 已有属性：column/type 显式提交（空串 = 有意清空/解绑），省略会被服务端当“未提交”保留旧值
          p.column = r.column.trim();
          p.type = r.type.trim();
        }
        return p;
      });
    if (payloadProps.length) patch.properties = payloadProps;

    const payloadLinks = links
      .filter((r) => !r.marked && r.target.trim())
      // 已有关系只有在说明被改过时才提交（身份字段 type/target 只读，提交也是同值）
      .filter((r) => r.isNew || r.description.trim() !== r.descOrig.trim())
      .map((r) => {
        const ext = cross.isExternal(r.target);
        const l: Record<string, unknown> = { type: r.type.trim(), target: r.target.trim() };
        // 跨系统目标不推导 join：填了 join_on 也只会落一条“未生成 join”告警，不给假成功入口
        if (r.isNew && !ext && r.joinOn.trim()) l.join_on = r.joinOn.trim();
        if (r.description.trim()) l.description = r.description.trim();
        return l;
      });
    if (payloadLinks.length) patch.links = payloadLinks;

    const removeProps = props.filter((r) => r.marked && !r.isNew && r.name.trim()).map((r) => r.name);
    const removeLinks = links.filter((r) => r.marked && !r.isNew)
      .map((r) => ({ type: r.type, target: r.target }));

    setSubmitting(true);
    try {
      const { data } = await ontologyApi.patchObject(modelId, objectKey, {
        patch,
        ...(removeProps.length ? { remove_properties: removeProps } : {}),
        ...(removeLinks.length ? { remove_links: removeLinks } : {}),
        // 指纹原样回传：服务端据此判「我看到的这个对象是否已被别人改过」
        base_object_fingerprint: fingerprint,
      });
      setObjResult(data);
      setConflict(null);
      toast.success(data.mode === 'unchanged' ? t('k_2c322aed9b') : t('k_06973ee557'));
      await onSubmitted();
      // 提交成功后基线已变（草案更新 → 指纹变）：重拉片段，后续提交才不会拿旧指纹撞 409
      if (data.mode !== 'unchanged') await loadFragment(objectKey, { keepResult: true });
    } catch (e: any) {
      const status = e?.response?.status;
      const detail = e?.response?.data?.detail;
      if (status === 409 && detail && typeof detail === 'object') {
        setConflict({
          message: String(detail.message || ''),
          currentFingerprint: String(detail.current_fingerprint || ''),
          latest: (detail.latest as Record<string, unknown>) || null,
        });
        toast.error(t('k_533f25eb3d'));
      } else {
        toast.error(detailText(e, t('k_f5742fb4fa')));
      }
    } finally {
      setSubmitting(false);
    }
  };

  const submitDoc = async () => {
    if (submitting) return;
    const sources = sourcesText.split('\n').map((s) => s.trim()).filter(Boolean);
    const patch: { name?: string; domain?: string; description?: string; sources?: string[] } = {};
    const nextName = modelName.trim();
    if (nextName !== docBase.name) patch.name = nextName;
    if (domain.trim() !== docBase.domain) patch.domain = domain;
    if (docDescription.trim() !== docBase.description) patch.description = docDescription;
    if (JSON.stringify(sources) !== JSON.stringify(docBase.sources)) patch.sources = sources;
    if (!Object.keys(patch).length) {
      setDocResult({ mode: 'unchanged', model_id: modelId, changed_fields: [], draft_pending: false });
      toast.success(t('k_2c322aed9b'));
      return;
    }
    setSubmitting(true);
    try {
      const { data } = await ontologyApi.patchScalars(modelId, patch);
      setDocResult(data);
      toast.success(data.mode === 'unchanged' ? t('k_2c322aed9b') : t('k_06973ee557'));
      await onSubmitted();
      if (data.mode !== 'unchanged') {
        setDocBase({
          name: nextName,
          domain: domain.trim(), description: docDescription.trim(), sources,
        });
      }
    } catch (e) {
      toast.error(detailText(e, t('k_f5742fb4fa')));
    } finally {
      setSubmitting(false);
    }
  };

  // 无 ontology:save 时入口本就不该出现（父层按权限码显隐），这里兜底不渲染任何可点的东西
  if (!canEdit) return null;

  const noObjects = objectOptions.length === 0;
  const canSubmitObject = !!objectKey && !!fragment && !fragLoading && !submitting;
  const canSubmitDoc = !docLoading && !submitting;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-4xl max-h-[88vh] flex flex-col">
        <DialogHeader>
          <DialogTitle>{t('k_faad079aa1')}</DialogTitle>
        </DialogHeader>
        <p className="text-xs text-muted-foreground">{t('k_30050af4ef')}</p>

        {systemReadOnly ? (
          <div className="py-8 text-center text-sm text-sky-700">{t('k_68dede5b5a')}</div>
        ) : (
          <Tabs value={tab} onValueChange={(v) => setTab(v as 'object' | 'doc')} className="flex-1 min-h-0 flex flex-col">
            <TabsList>
              <TabsTrigger value="object">{t('k_14938b6220')}</TabsTrigger>
              <TabsTrigger value="doc">{t('k_38f519304a')}</TabsTrigger>
            </TabsList>

            {/* ── 对象变更 ── */}
            <TabsContent value="object" className="flex-1 min-h-0">
              <ScrollArea className="h-[58vh] pr-2">
                {noObjects ? (
                  <div className="py-8 text-center text-sm text-muted-foreground">{t('k_47cf01f9ed')}</div>
                ) : (
                  <div className="space-y-4 text-sm">
                    <div className="grid grid-cols-2 gap-3">
                      <div>
                        <label className="text-xs font-medium block mb-1">{t('k_0d14cc5e65')}</label>
                        <Select value={objectKey} onValueChange={pickObject}>
                          <SelectTrigger className="h-8 text-xs"><SelectValue /></SelectTrigger>
                          <SelectContent>
                            {objectOptions.map((o) => (
                              <SelectItem key={o.key} value={o.key}>{o.name}</SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                      </div>
                      <div>
                        <label className="text-xs font-medium block mb-1">{t('k_17dbbad889')}</label>
                        <Input className="h-8 text-xs" value={primaryTable}
                          aria-label={t('k_17dbbad889')}
                          onChange={(e) => setPrimaryTable(e.target.value)}
                          onBlur={() => void loadColumns(objectKey, primaryTable)} />
                      </div>
                      <div>
                        <label className="text-xs font-medium block mb-1">{t('k_c10bbf5ddd')}</label>
                        <Input className="h-8 text-xs" value={displayName}
                          aria-label={t('k_c10bbf5ddd')}
                          onChange={(e) => setDisplayName(e.target.value)} />
                      </div>
                      <div>
                        <label className="text-xs font-medium block mb-1">{t('k_26670dda42')}</label>
                        <Input className="h-8 text-xs" value={description}
                          aria-label={t('k_26670dda42')}
                          onChange={(e) => setDescription(e.target.value)} />
                      </div>
                    </div>

                    <div>
                      <label className="text-xs font-medium block mb-1">{t('k_78c909e6ce')}</label>
                      <Input className="h-8 text-xs" value={aliasInput}
                        aria-label={t('k_78c909e6ce')}
                        placeholder={t('k_78c909e6ce')}
                        onChange={(e) => setAliasInput(e.target.value)} />
                      <p className="mt-1 text-[11px] text-muted-foreground">{t('k_cb45175d29')}</p>
                      {!!fragment?.object?.aliases?.length && (
                        <div className="mt-1 flex flex-wrap items-center gap-1">
                          <span className="text-[11px] text-muted-foreground">{t('k_ec537c546d')}：</span>
                          {fragment.object.aliases.map((a) => (
                            <Badge key={a} variant="outline" className="text-[10px]">{a}</Badge>
                          ))}
                        </div>
                      )}
                    </div>

                    {/* 属性 */}
                    <div className="space-y-1.5 border-t pt-3">
                      <div className="flex items-center gap-2">
                        <span className="text-xs font-medium">{t('k_24d67862f8')}</span>
                        <span className="text-[11px] text-muted-foreground tabular-nums">{props.length}</span>
                        <div className="flex-1" />
                        <Button size="sm" variant="outline" className="h-7 text-xs" onClick={addProp}>
                          <Plus className="h-3 w-3 mr-1" />{t('k_7a1e5c3b90')}
                        </Button>
                      </div>
                      {!!columnsNote && (
                        <p className="text-[11px] text-amber-600">{columnsNote}</p>
                      )}
                      {props.map((row, i) => (
                        <div key={i} className={`flex items-center gap-2 ${row.marked ? 'opacity-60' : ''}`}>
                          <Input className="h-8 text-xs flex-1" value={row.name}
                            aria-label={t('k_f18a118e3d')}
                            readOnly={!row.isNew} disabled={row.marked}
                            placeholder={t('k_f18a118e3d')}
                            onChange={(e) => updateProp(i, { name: e.target.value, dirty: true })} />
                          {columns.length ? (
                            <Select value={row.column || undefined} disabled={row.marked}
                              onValueChange={(v) => updateProp(i, { column: v, dirty: true })}>
                              <SelectTrigger className="h-8 w-52 text-xs" aria-label={t('k_01abb91e2f')}>
                                <SelectValue placeholder={t('k_1ed9cd5e99')} />
                              </SelectTrigger>
                              <SelectContent>
                                {columnOptionsFor(row).map((c) => (
                                  <SelectItem key={c.value} value={c.value}>{c.label}</SelectItem>
                                ))}
                              </SelectContent>
                            </Select>
                          ) : (
                            <Input className="h-8 w-52 text-xs" value={row.column} disabled={row.marked}
                              aria-label={t('k_01abb91e2f')}
                              placeholder={t('k_01abb91e2f')}
                              onChange={(e) => updateProp(i, { column: e.target.value, dirty: true })} />
                          )}
                          <Input className="h-8 w-28 text-xs" value={row.type} disabled={row.marked}
                            aria-label={t('k_e4e46c7235')}
                            placeholder={t('k_e4e46c7235')}
                            onChange={(e) => updateProp(i, { type: e.target.value, dirty: true })} />
                          <Button size="sm" variant="ghost" className="h-8 text-xs"
                            onClick={() => updateProp(i, { marked: !row.marked })}>
                            {row.marked ? t('k_9fcefd8dc8') : t('k_3755f56f2f')}
                          </Button>
                        </div>
                      ))}
                    </div>

                    {/* 关系 */}
                    <div className="space-y-1.5 border-t pt-3">
                      <div className="flex items-center gap-2">
                        <span className="text-xs font-medium">{t('k_eefd831645')}</span>
                        <span className="text-[11px] text-muted-foreground tabular-nums">{links.length}</span>
                        <div className="flex-1" />
                        <Button size="sm" variant="outline" className="h-7 text-xs" onClick={addLink}>
                          <Plus className="h-3 w-3 mr-1" />{t('k_7fdcd75c40')}
                        </Button>
                      </div>
                      {/* 跨系统目标清单读不到时必须上屏：否则用户以为“没有跨系统选项”，
                          只能去手输 key 或放弃建模（no-silent-degradation） */}
                      {!!cross.error && (
                        <div className="flex items-start gap-1.5 rounded-md border border-amber-500/30 bg-amber-500/5 px-2 py-1.5 text-[11px] text-amber-600">
                          <Info className="h-3 w-3 mt-0.5 shrink-0" />
                          <span className="min-w-0 flex-1">
                            {t('k_x01extfaile1')}
                            <span className="break-all">{cross.error}</span>
                          </span>
                          <button className="underline underline-offset-2" onClick={cross.reload}>
                            {t('k_e2d53a6d3a')}
                          </button>
                        </div>
                      )}
                      {links.map((row, i) => {
                        const ext = cross.isExternal(row.target);
                        return (
                        <div key={i} className={`flex flex-wrap items-center gap-2 ${row.marked ? 'opacity-60' : ''}`}>
                          <Input className="h-8 text-xs w-32" value={row.type}
                            aria-label={t('k_9d0d00b8f5')}
                            readOnly={!row.isNew} disabled={row.marked}
                            placeholder={t('k_9d0d00b8f5')}
                            onChange={(e) => updateLink(i, { type: e.target.value, dirty: true })} />
                          {row.isNew ? (
                            <Select value={row.target || undefined}
                              onValueChange={(v) => updateLink(i, { target: v, dirty: true })}>
                              <SelectTrigger className="h-8 flex-1 text-xs">
                                <SelectValue placeholder={t('k_49e81f5ea5')} />
                              </SelectTrigger>
                              <SelectContent>
                                {/* 两个系统各自建模、不合并：目标可以是其他生效模型的对象（图关系，不进 SQL） */}
                                <SelectGroup>
                                  <SelectLabel>{t('k_x01owngrp001')}</SelectLabel>
                                  {targetOptions.map((o) => (
                                    <SelectItem key={o.key} value={o.key}>{o.name}</SelectItem>
                                  ))}
                                </SelectGroup>
                                {crossOptions.length > 0 && (
                                  <SelectGroup>
                                    <SelectLabel>{t('k_x01extgrp001')}</SelectLabel>
                                    {crossOptions.map((o) => (
                                      <SelectItem key={o.key} value={o.key}>
                                        {cross.nameOf(o.key)}
                                      </SelectItem>
                                    ))}
                                  </SelectGroup>
                                )}
                              </SelectContent>
                            </Select>
                          ) : (
                            <span className="flex-1 truncate text-xs" title={row.target}>{nameOf(row.target)}</span>
                          )}
                          {row.isNew && !ext && (
                            <Input className="h-8 w-56 text-xs" value={row.joinOn}
                              aria-label={t('k_8d414c4e79')}
                              placeholder={t('k_8d414c4e79')}
                              onChange={(e) => updateLink(i, { joinOn: e.target.value })} />
                          )}
                          {row.isNew && ext && (
                            <span className="w-56 text-[11px] leading-tight text-muted-foreground">
                              {t('k_x01extnote001')}
                            </span>
                          )}
                          <Button size="sm" variant="ghost" className="h-8 text-xs"
                            onClick={() => updateLink(i, { marked: !row.marked })}>
                            {row.marked ? t('k_9fcefd8dc8') : t('k_3755f56f2f')}
                          </Button>
                          <Input className="h-8 w-full text-xs" value={row.description} disabled={row.marked}
                            aria-label={t('k_x01descarga1')}
                            placeholder={ext ? t('k_x01desphint2') : t('k_x01desphint1')}
                            onChange={(e) => updateLink(i, { description: e.target.value, dirty: true })} />
                        </div>
                        );
                      })}
                    </div>

                    {fragLoading && (
                      <div className="py-4 text-center text-xs text-muted-foreground">
                        <Loader2 className="h-3.5 w-3.5 mr-1 inline animate-spin" />{t('k_300ee3dee4')}
                      </div>
                    )}
                    {!!fragError && (
                      <div className="flex items-center gap-2 text-xs text-red-600">
                        <AlertTriangle className="h-3.5 w-3.5" />
                        <span className="flex-1">{fragError}</span>
                        <Button size="sm" variant="outline" className="h-7 text-xs"
                          onClick={() => void loadFragment(objectKey)}>
                          <RefreshCw className="h-3 w-3 mr-1" />{t('k_e2d53a6d3a')}
                        </Button>
                      </div>
                    )}

                    {/* 冲突：只拒该对象，给「载入最新内容」重试 */}
                    {conflict && (
                      <div className="rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 space-y-2">
                        <p className="text-xs font-medium text-amber-700 flex items-center gap-1">
                          <AlertTriangle className="h-3.5 w-3.5" />{t('k_533f25eb3d')}
                        </p>
                        <p className="text-xs text-muted-foreground">{t('k_0c2c67d904')}</p>
                        {!!conflict.message && (
                          <p className="text-[11px] text-muted-foreground">{conflict.message}</p>
                        )}
                        <Button size="sm" variant="outline" className="h-7 text-xs"
                          onClick={() => void loadFragment(objectKey)}>
                          <RefreshCw className="h-3 w-3 mr-1" />{t('k_29e0f9712c')}
                        </Button>
                      </div>
                    )}

                    {objResult && (
                      <div className="rounded-lg border border-border p-3 space-y-2">
                        {objResult.mode === 'unchanged' ? (
                          <p className="text-xs text-muted-foreground">{t('k_2c322aed9b')}</p>
                        ) : (
                          <p className="text-xs font-medium text-green-600">{t('k_06973ee557')}</p>
                        )}
                        {objResult.destructive && (
                          <div className="text-xs text-red-600 space-y-1">
                            <p className="font-medium flex items-center gap-1">
                              <AlertTriangle className="h-3.5 w-3.5" />{t('k_17825a61ab')}
                            </p>
                            <p>{t('k_dd6dce36ad')}</p>
                          </div>
                        )}
                        {!!objResult.warnings?.length && (
                          <ul className="list-disc pl-5 text-xs text-amber-700 space-y-0.5">
                            {objResult.warnings.map((w, i) => <li key={i}>{w}</li>)}
                          </ul>
                        )}
                        {!!objResult.note && (
                          <p className="text-[11px] text-muted-foreground">{objResult.note}</p>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </ScrollArea>
            </TabsContent>

            {/* ── 文档信息 ── */}
            <TabsContent value="doc" className="flex-1 min-h-0">
              <ScrollArea className="h-[58vh] pr-2">
                <div className="space-y-3 text-sm">
                  <div>
                    <label className="text-xs font-medium block mb-1">{t('ontologyModelName')}</label>
                    <Input className="h-8 text-xs" value={modelName} aria-label={t('ontologyModelName')}
                      onChange={(e) => setModelName(e.target.value)} />
                    <p className="mt-1 text-[11px] text-muted-foreground">{t('ontologyModelNameHint')}</p>
                  </div>
                  <div>
                    <label className="text-xs font-medium block mb-1">{t('k_8ee886ba9d')}</label>
                    <Input className="h-8 text-xs" value={domain} aria-label={t('k_8ee886ba9d')}
                      onChange={(e) => setDomain(e.target.value)} />
                  </div>
                  <div>
                    <label className="text-xs font-medium block mb-1">{t('k_26670dda42')}</label>
                    <Textarea rows={4} value={docDescription} aria-label={t('k_26670dda42')}
                      onChange={(e) => setDocDescription(e.target.value)} />
                  </div>
                  <div>
                    <label className="text-xs font-medium block mb-1">{t('k_69cf4c60a8')}</label>
                    <Textarea rows={4} value={sourcesText} aria-label={t('k_69cf4c60a8')}
                      onChange={(e) => setSourcesText(e.target.value)} />
                  </div>
                  {docLoading && (
                    <div className="py-2 text-center text-xs text-muted-foreground">
                      <Loader2 className="h-3.5 w-3.5 mr-1 inline animate-spin" />{t('k_300ee3dee4')}
                    </div>
                  )}
                  {docResult && (
                    <div className="rounded-lg border border-border p-3 space-y-2">
                      {docResult.mode === 'unchanged' ? (
                        <p className="text-xs text-muted-foreground">{t('k_2c322aed9b')}</p>
                      ) : (
                        <p className="text-xs font-medium text-green-600">{t('k_06973ee557')}</p>
                      )}
                      {docResult.destructive && (
                        <div className="text-xs text-red-600 space-y-1">
                          <p className="font-medium flex items-center gap-1">
                            <AlertTriangle className="h-3.5 w-3.5" />{t('k_17825a61ab')}
                          </p>
                          <p>{t('k_dd6dce36ad')}</p>
                        </div>
                      )}
                      {!!docResult.warnings?.length && (
                        <ul className="list-disc pl-5 text-xs text-amber-700 space-y-0.5">
                          {docResult.warnings.map((w, i) => <li key={i}>{w}</li>)}
                        </ul>
                      )}
                      {!!docResult.note && (
                        <p className="text-[11px] text-muted-foreground">{docResult.note}</p>
                      )}
                    </div>
                  )}
                </div>
              </ScrollArea>
            </TabsContent>
          </Tabs>
        )}

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={submitting}>
            {t('k_4d0b4688c7')}
          </Button>
          {!systemReadOnly && (
            <Button
              onClick={() => (tab === 'object' ? void submitObject() : void submitDoc())}
              disabled={tab === 'object' ? !canSubmitObject : !canSubmitDoc}
            >
              {submitting && <Loader2 className="h-4 w-4 mr-1 animate-spin" />}
              {submitting ? t('k_93134eeefe') : t('k_13a02bd3dc')}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
