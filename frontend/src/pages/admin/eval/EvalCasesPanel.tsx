/**
 * 用例管理面板：服务端检索（层/契约/状态/标签/启停/关键词）+ 服务端分页 + 结构化编辑表单。
 *
 * 相对旧版的三处实质改动：
 *  1. 筛选与分页全部下推服务端：旧版一次拉全量在前端切片，「搜索」只在已
 *     加载的那一屏里生效；且分组内共用一个页码（切组会串页）。
 *  2. 表单按 (层, 能力契约) 预填 payload/expected 骨架，裸 JSON 文本框降级为
 *     「高级」折叠项。旧版把两个 JSON 文本框直接摊给运营同学，只能提交后被后端
 *     拒收才知道键名写错。
 *  3. 用例状态三态可标注，且 retired / known_defect 必须写原因（与后端同一口径）。
 *     删除不再是表达"这条用例针对的形态没了"的手段 —— 那会掩盖覆盖度流失。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Badge } from '@/components/ui/badge';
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
import { Plus } from 'lucide-react';
import client from '@/api/client';
import {
  CASE_STATUS_LABEL, SUITE_LABEL, expectList, templateFor,
  type CapabilityMeta, type CaseStatus, type CaseTagOption, EvalCase, type SuiteMeta,
} from './shared';
import { useTranslation } from 'react-i18next';
import { t as tr } from '@/i18n/runtime';

interface Props {
  suites: SuiteMeta[];
  capabilities: CapabilityMeta[];
  /** 概览矩阵点击带入的预填目标 */
  preset: { suite: string; capability: string; nonce: number } | null;
  /** 壳层「刷新」按钮：递增即重拉当前筛选结果 */
  refreshToken: number;
  /** 增删改后通知壳层刷新覆盖矩阵与发布前检查 */
  onChanged: () => void;
}

const EMPTY = {
  case_key: '', suite: 'compile', question: '', capability: '',
  case_status: 'active', status_note: '', tags: '',
  payload: '{}', expected: '{}', note: '', sort: 0,
};

export default function EvalCasesPanel({
  suites, capabilities, preset, refreshToken, onChanged,
}: Props) {
  const { t } = useTranslation('ui');
  const [rows, setRows] = useState<EvalCase[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [suite, setSuite] = useState('');
  const [capability, setCapability] = useState('');
  const [caseStatus, setCaseStatus] = useState('');
  const [tag, setTag] = useState('');
  const [active, setActive] = useState('all');
  const [tagOptions, setTagOptions] = useState<CaseTagOption[]>([]);
  const keyword = useKeywordFilter(() => setPage(1));
  const hasFilter = Boolean(suite || capability || caseStatus || tag
    || active !== 'all' || keyword.committed.trim());
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  // 增删改后重拉当前页（refreshToken 只管外部刷新，两者分开避免互相触发）
  const [reload, setReload] = useState(0);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<EvalCase | null>(null);
  const [form, setForm] = useState({ ...EMPTY });
  const [saving, setSaving] = useState(false);
  const [advanced, setAdvanced] = useState(false);
  // payload/expected 是否仍是模板原文：只有在没人改过时才随层/契约切换刷新，
  // 否则用户填一半就被模板盖掉，是比不给模板更坏的体验。
  const [pristine, setPristine] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await client.get('/eval/cases', {
        params: {
          suite: suite || undefined, capability: capability || undefined,
          case_status: caseStatus || undefined, tags: tag || undefined,
          active, keyword: keyword.committed.trim() || undefined,
          page, page_size: pageSize,
        },
      });
      const items = expectList(data, tr('k_c4819b2d07')) as EvalCase[];
      setRows(items);
      setTotal(Number(data.total) || 0);
      setError('');
      // 删/停后当前页可能被筛空：收敛到上一页，不停在空白页
      if (items.length === 0 && page > 1) setPage(page - 1);
    } catch (e: any) {
      const msg = e.message || e.response?.data?.detail || tr('k_4d14eab7ca');
      setError(msg);
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  }, [suite, capability, caseStatus, tag, active, keyword.committed,
      page, pageSize, reload, refreshToken]);

  useEffect(() => { load(); }, [load]);

  // 标签候选只拉一次：选项全集不随筛选变（跳来跳去会让人以为标签被删了）
  const tagsLoaded = useRef(false);
  useEffect(() => {
    if (tagsLoaded.current) return;
    tagsLoaded.current = true;
    client.get('/eval/case-tags')
      .then(({ data }) => setTagOptions(Array.isArray(data?.items) ? data.items : []))
      .catch((e: any) => toast.error(e?.response?.data?.detail || t('k_6e9afa4dc4')));
  }, [t]);

  const resetFilters = () => {
    setSuite(''); setCapability(''); setCaseStatus(''); setTag(''); setActive('all');
    keyword.clear();
    setPage(1);
  };


  const openCreateWith = (suite: string, capability: string) => {
    const tpl = templateFor(suite, capability);
    setEditing(null);
    setForm({
      ...EMPTY, suite: (suite || 'compile') as any, capability: capability || '',
      payload: tpl?.payload || '{}', expected: tpl?.expected || '{}',
    });
    setPristine(Boolean(tpl));
    setAdvanced(!tpl);
    setFormOpen(true);
  };

  const capLabel = (k: string) =>
    capabilities.find(c => c.key === k)?.label || k;

  // 概览矩阵跳转：nonce 变化时消费一次（渲染期直接 setState 会触发 React 错误）
  useEffect(() => {
    if (preset) openCreateWith(preset.suite, preset.capability);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [preset?.nonce]);

  const openCreate = () => openCreateWith(suite || 'compile', '');

  const openEdit = (c: EvalCase) => {
    setEditing(c);
    setForm({
      case_key: c.case_key, suite: c.suite, question: c.question,
      capability: c.capability || '', case_status: c.case_status || 'active',
      status_note: c.status_note || '', tags: c.tags || '',
      payload: JSON.stringify(c.payload ?? {}, null, 2),
      expected: JSON.stringify(c.expected ?? {}, null, 2),
      note: c.note || '', sort: c.sort || 0,
    });
    setAdvanced(true);   // 编辑既有用例时默认露出 JSON，便于核对真实内容
    setFormOpen(true);
  };

  /** 换层/换契约时刷新模板；仅当两侧仍是无人改动的模板原文才替换。 */
  const applyTemplate = (suite: string, capability: string) => {
    const tpl = templateFor(suite, capability);
    setForm(f => {
      if (!tpl) return { ...f, suite, capability };
      const oldTpl = templateFor(f.suite, f.capability);
      const payloadUntouched = !oldTpl || (pristine ? true : f.payload === oldTpl.payload);
      const expectedUntouched = !oldTpl || (pristine ? true : f.expected === oldTpl.expected);
      return {
        ...f, suite, capability,
        payload: payloadUntouched ? tpl.payload : f.payload,
        expected: expectedUntouched ? tpl.expected : f.expected,
      };
    });
    if (!tpl) setPristine(false);
  };

  const saveCase = async () => {
    let payload: unknown, expected: unknown;
    try { payload = JSON.parse(form.payload || '{}'); }
    catch { toast.error(t('k_eccbea3a6d')); return; }
    try { expected = JSON.parse(form.expected || '{}'); }
    catch { toast.error(t('k_4c59fb400b')); return; }

    const body = {
      case_key: form.case_key.trim(), suite: form.suite, question: form.question,
      capability: form.capability, case_status: form.case_status,
      status_note: form.status_note.trim(),
      tags: String(form.tags || '').split(',').map(s => s.trim()).filter(Boolean),
      payload, expected, note: form.note, sort: Number(form.sort) || 0,
      is_active: editing?.is_active ?? 1,
    };
    if (!body.case_key) { toast.error(t('k_ae1a426649')); return; }
    if (!body.question) { toast.error(t('k_417c962557')); return; }
    if (!body.capability) { toast.error(t('k_aa562fe5f9')); return; }
    if (body.case_status !== 'active' && !body.status_note) {
      toast.error(t('k_d692215b0d'));
      return;
    }

    setSaving(true);
    try {
      if (editing) await client.put(`/eval/cases/${editing.id}`, body);
      else await client.post('/eval/cases', body);
      toast.success(editing ? t('k_455e9e3a53') : t('k_ebae97ed7b'));
      setFormOpen(false);
      setReload(n => n + 1);
      onChanged();
    } catch (e: any) {
      // 后端会明确回"用例不合法/标识已存在"，原样透出，不做静默降级
      toast.error(e.response?.data?.detail || t('k_6de920b4e4'));
    } finally {
      setSaving(false);
    }
  };

  const remove = async (c: EvalCase) => {
    try {
      await client.delete(`/eval/cases/${c.id}`);
      toast.success(t('k_4e1e395f5c'));
      setReload(n => n + 1);
      onChanged();
    } catch (e: any) {
      toast.error(e.response?.data?.detail || t('k_acf0664a54'));
    }
  };

  const toggleActive = async (c: EvalCase) => {
    try {
      await client.post(`/eval/cases/${c.id}/active`, null, { params: { active: !c.is_active } });
      setReload(n => n + 1);
      onChanged();
    } catch (e: any) {
      toast.error(e.response?.data?.detail || t('k_5fa802bef5'));
    }
  };

  const Row = (c: EvalCase) => (
    <tr key={c.id} className="border-t align-top">
      <td className="p-2 font-mono text-[10px] max-w-[180px] break-all" title={c.case_key}>
        {c.case_key}
      </td>
      <td className="p-2"><Badge variant="outline" className="text-[9px]">{SUITE_LABEL[c.suite]}</Badge></td>
      <td className="p-2 max-w-[320px]" title={c.question}>
        <div className="truncate">{c.question}</div>
        {c.note && <div className="text-[10px] text-muted-foreground truncate">{c.note}</div>}
      </td>
      <td className="p-2 text-[10px]">
        {c.capability ? (
          <div title={c.capability}>
            <div>{capLabel(c.capability)}</div>
            <div className="font-mono text-[9px] text-muted-foreground">{c.capability}</div>
          </div>
        ) : <span className="text-muted-foreground">{t('k_19edabbb93')}</span>}
      </td>
      <td className="p-2 text-muted-foreground text-[10px] max-w-[120px] break-all">{c.tags}</td>
      <td className="p-2">
        <div className="flex flex-col gap-0.5">
          <Badge variant={c.is_active ? 'default' : 'outline'} className="text-[9px]">
            {c.is_active ? t('k_d4e9ca3dd4') : t('k_5c56a88945')}
          </Badge>
          {c.case_status !== 'active' && (
            <Badge variant="destructive" className="text-[9px]" title={c.status_note}>
              {CASE_STATUS_LABEL[c.case_status] || c.case_status}
            </Badge>
          )}
        </div>
      </td>
      <td className="p-2">
        <div className="flex gap-1">
          <Button variant="ghost" size="sm" className="h-6 px-1.5 text-[11px]" onClick={() => openEdit(c)}>{t("k_a7f814c0a4")}</Button>
          <Button variant="ghost" size="sm" className="h-6 px-1.5 text-[11px]" onClick={() => toggleActive(c)}>
            {c.is_active ? t('k_5c56a88945') : t('k_d4e9ca3dd4')}
          </Button>
          <Button variant="ghost" size="sm" className="h-6 px-1.5 text-[11px] text-destructive" onClick={() => remove(c)}>
            {t('k_3755f56f2f')}
          </Button>
        </div>
      </td>
    </tr>
  );

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      {/* 检索条件：下拉选项来自服务端清单（层/契约/标签），不让人手抄内部值 */}
      <div className="flex items-center gap-2 flex-wrap shrink-0">
        <Select value={suite || 'all'} onValueChange={v => { setSuite(v === 'all' ? '' : v); setPage(1); }}>
          <SelectTrigger className="w-[180px] h-8" aria-label={t('k_0e8e7b44a1')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_6338337c82')}</SelectItem>
            {suites.map(s => <SelectItem key={s.suite} value={s.suite}>{s.label}</SelectItem>)}
          </SelectContent>
        </Select>
        <Select value={capability || 'all'} onValueChange={v => { setCapability(v === 'all' ? '' : v); setPage(1); }}>
          <SelectTrigger className="w-[150px] h-8" aria-label={t('k_b13ab1ec69')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_649951e0df')}</SelectItem>
            {capabilities.map(c => <SelectItem key={c.key} value={c.key}>{c.label}</SelectItem>)}
          </SelectContent>
        </Select>
        <Select value={caseStatus || 'all'} onValueChange={v => { setCaseStatus(v === 'all' ? '' : v); setPage(1); }}>
          <SelectTrigger className="w-[150px] h-8" aria-label={t('k_33740fa0c8')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_94a82598be')}</SelectItem>
            {Object.entries(CASE_STATUS_LABEL).map(([k, label]) => (
              <SelectItem key={k} value={k}>{label}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={tag || 'all'} onValueChange={v => { setTag(v === 'all' ? '' : v); setPage(1); }}>
          <SelectTrigger className="w-[160px] h-8" aria-label={t('k_ae0a7afece')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{tagOptions.length ? t('k_ffd92f5524') : t('k_c0a19ca7ac')}</SelectItem>
            {tagOptions.map(o => (
              <SelectItem key={o.value} value={o.value}>{o.value}（{o.count}）</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={active} onValueChange={v => { setActive(v); setPage(1); }}>
          <SelectTrigger className="w-[120px] h-8" aria-label={t('k_ee310955d0')}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t('k_e0c77ccc23')}</SelectItem>
            <SelectItem value="enabled">{t('k_d4e9ca3dd4')}</SelectItem>
            <SelectItem value="disabled">{t('k_5c56a88945')}</SelectItem>
          </SelectContent>
        </Select>
        <Input
          value={keyword.input} className="h-8 text-xs w-[240px]"
          onChange={e => keyword.setInput(e.target.value)}
          placeholder={t("k_6f79f0520c")}
        />
        <Badge variant="outline" className="text-[10px]">{t('k_1d961ef9b0', { p0: total })}</Badge>
        {hasFilter && (
          <Button variant="ghost" size="sm" className="h-7 text-xs" onClick={resetFilters}>{t("k_3d81345303")}</Button>
        )}
        <div className="flex-1" />
        <Button size="sm" onClick={openCreate}><Plus className="h-3.5 w-3.5 mr-1" />{t("k_bd0f17d872")}</Button>
      </div>

      {loading && <div className="text-xs text-muted-foreground p-4 shrink-0">{t("k_300ee3dee4")}</div>}
      {!loading && error && (
        <div className="text-xs text-destructive p-4 border border-destructive/40 rounded shrink-0">
          {t('k_fc3f31a5be', { p0: error })}
        </div>
      )}

      {!error && (
        // 表体自己滚（表头吸顶），分页条作为 flex 尾根放在滚动口外：不滚屏也能看到共几条
        <div className="flex min-h-0 flex-1 flex-col border rounded-md overflow-hidden">
          <div className="relative min-h-0 flex-1 overflow-auto">
            <table className="w-full text-xs">
              <thead className="sticky top-0 z-10 bg-muted">
                <tr className="text-left">
                  <th className="p-2">{t("k_3537d5ef90")}</th>
                  <th className="p-2">{t("k_7895e237ab")}</th>
                  <th className="p-2">{t("k_658c372969")}</th>
                  <th className="p-2">{t("k_b13ab1ec69")}</th>
                  <th className="p-2">{t("k_ae0a7afece")}</th>
                  <th className="p-2">{t("k_62e951a692")}</th>
                  <th className="p-2 w-[170px]">{t("k_f3ea6d345e")}</th>
                </tr>
              </thead>
              <tbody>
                {!loading && rows.length === 0 && (
                  <tr><td colSpan={7} className="text-center text-xs text-muted-foreground p-4 border-t">
                    {hasFilter ? t('k_e953193d11') : t("k_d8ffbc4277")}
                  </td></tr>
                )}
                {rows.map(Row)}
              </tbody>
            </table>
          </div>
          {/* total 来自服务端 COUNT(*)：这就是“命中多少条”，不是当页条数 */}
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
      )}

      <Dialog open={formOpen} onOpenChange={setFormOpen}>
        <DialogContent className="max-w-2xl max-h-[88vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editing ? t('k_d9e9624b63', { p0: editing.case_key }) : t('k_ceb1b112dc')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-3">
              <div>
                <Label className="mb-1 block" htmlFor="f-case-key">{t("k_a4c5678ffd")}</Label>
                <Input id="f-case-key" value={form.case_key} disabled={!!editing}
                  onChange={e => setForm({ ...form, case_key: e.target.value })}
                  placeholder={t('k_8b59a05fc3')} />
              </div>
              <div>
                <Label className="mb-1 block" htmlFor="f-question">{t("k_6b8161bae7")}</Label>
                <Input id="f-question" value={form.question} onChange={e => setForm({ ...form, question: e.target.value })} />
              </div>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <Label className="mb-1 block" htmlFor="f-suite">{t("k_92c584cc52")}</Label>
                <Select value={form.suite} onValueChange={v => applyTemplate(v, form.capability)}>
                  <SelectTrigger id="f-suite"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {suites.map(s => <SelectItem key={s.suite} value={s.suite}>{s.label}</SelectItem>)}
                  </SelectContent>
                </Select>
                {suites.find(s => s.suite === form.suite)?.scope_note && (
                  <p className="mt-1 text-[10px] text-muted-foreground">
                    {suites.find(s => s.suite === form.suite)!.scope_note}
                  </p>
                )}
              </div>
              <div>
                <Label className="mb-1 block" htmlFor="f-capability">{t("k_dd80fe4b59")}</Label>
                <Select value={form.capability || undefined}
                  onValueChange={v => applyTemplate(form.suite, v)}>
                  <SelectTrigger id="f-capability"><SelectValue placeholder={t("k_85e7b2efd1")} /></SelectTrigger>
                  <SelectContent>
                    {capabilities.map(c => <SelectItem key={c.key} value={c.key}>{c.label}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <Label className="mb-1 block" htmlFor="f-status">{t("k_33740fa0c8")}</Label>
                <Select value={form.case_status}
                  onValueChange={v => setForm({ ...form, case_status: v as CaseStatus })}>
                  <SelectTrigger id="f-status"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {Object.entries(CASE_STATUS_LABEL).map(([k, label]) => (
                      <SelectItem key={k} value={k}>{label}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div>
                <Label className="mb-1 block" htmlFor="f-tags">{t("k_cc22c8c7e5")}</Label>
                <Input id="f-tags" value={form.tags} onChange={e => setForm({ ...form, tags: e.target.value })}
                  placeholder={t('k_a5a5c099a6')} />
              </div>
            </div>

            {form.case_status !== 'active' && (
              <div>
                <Label className="mb-1 block" htmlFor="f-status-note">
                  {form.case_status === 'retired' ? t('k_917a39b0fb') : t('k_42c9d5959a')}
                </Label>
                <Textarea id="f-status-note" rows={2} value={form.status_note}
                  onChange={e => setForm({ ...form, status_note: e.target.value })}
                  placeholder={t("k_3f8d74f329")} />
                {form.case_status === 'retired' && (
                  <p className="mt-1 text-[10px] text-amber-600">
                    {t('k_3956d61743')}
                  </p>
                )}
              </div>
            )}

            {/* 结构化入口：按层+契约预填骨架，人只改值 */}
            <div className="border rounded p-2 space-y-2 bg-muted/20">
              <div className="flex items-center gap-2">
                <b className="text-xs">{t("k_462eca3f03")}</b>
                <Badge variant="outline" className="text-[10px]">
                  {templateFor(form.suite, form.capability) ? t('k_a8818d290e') : t('k_d595ba3821')}
                </Badge>
                <div className="flex-1" />
                <Button variant="ghost" size="sm" className="h-6 text-[11px]"
                  onClick={() => setAdvanced(a => !a)}>
                  {advanced ? t('k_f284116163') : t('k_aebfd25c62')}
                </Button>
              </div>
              {!advanced && templateFor(form.suite, form.capability) && (
                <pre className="text-[10px] font-mono whitespace-pre-wrap text-muted-foreground max-h-40 overflow-y-auto">
                  {`payload: ${templateFor(form.suite, form.capability)!.payload}\nexpected: ${templateFor(form.suite, form.capability)!.expected}`}
                </pre>
              )}
              {advanced && (
                <>
                  <div>
                    <Label className="mb-1 block" htmlFor="f-payload">{t("k_ef533aff3f")}</Label>
                    <Textarea id="f-payload" rows={6} className="font-mono text-[11px]"
                      value={form.payload}
                      onChange={e => { setPristine(false); setForm({ ...form, payload: e.target.value }); }} />
                  </div>
                  <div>
                    <Label className="mb-1 block" htmlFor="f-expected">
                      {tr('k_1c65ce549c')}{' '}<code className="ml-1 text-[10px] text-muted-foreground">
                        {(suites.find(s => s.suite === form.suite)?.expected_keys || []).join(' / ')}
                      </code>
                    </Label>
                    <Textarea id="f-expected" rows={6} className="font-mono text-[11px]"
                      value={form.expected}
                      onChange={e => { setPristine(false); setForm({ ...form, expected: e.target.value }); }} />
                  </div>
                </>
              )}
            </div>

            <div>
              <Label className="mb-1 block" htmlFor="f-note">{t("k_af58f3a06a")}</Label>
              <Input id="f-note" value={form.note} onChange={e => setForm({ ...form, note: e.target.value })} />
            </div>
            <p id="f-no-self-proof" className="text-[10px] text-muted-foreground">
              {t('k_23dcffc5f5')}
            </p>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setFormOpen(false)}>{t("k_4d0b4688c7")}</Button>
            <Button onClick={saveCase} disabled={saving}>{saving ? t('k_6644f06197') : t('k_fadf24dbc5')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
