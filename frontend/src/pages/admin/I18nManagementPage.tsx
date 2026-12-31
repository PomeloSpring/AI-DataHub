/**
 * 多语言管理台（/system/i18n，menu_key = system:i18n）。
 *
 * 双入口模式入口①：与看板编辑器就地英文位、指标/维度字典就地英文位读写**同一份**
 * `i18n` JSON 覆盖列。本页所有写入只发单路径 patch 给后端 `/i18n-admin/batch-save`
 * （服务端循环调原域服务层 `merge_i18n_patch` 深合并），绝不拿整棵旧快照覆盖写库。
 *
 * 边界（no-silent-degradation）：
 * - AI 起草只把模型草稿填进前端未保存草稿（跳过人工改过的未保存行），不自动落库；
 *   术语表读取失败（503）/ 模型失败（502）原样展示原因，不伪造翻译、不回退旧逻辑。
 * - 批量保存/AI 起草/CSV 导入单次上限 100 条：超限前端显式拒绝，不静默截断；
 *   保存部分失败逐条展示原因并保留失败行草稿与勾选，供修正后重试。
 * - 显示一律用资源业务名/字段中文标签（ui-resource-display），不裸显内部 id。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { RefreshCw, Sparkles, Download, Upload, Save, Trash2, Plus } from 'lucide-react';
import client from '@/api/client';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import { Switch } from '@/components/ui/switch';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select';
import PaginationBar, { DEFAULT_PAGE_SIZE } from '@/components/PaginationBar';
import { useHasPerm } from '@/stores/permissionStore';

const DOMAIN_OPTIONS = [
  { value: 'all', label: '全部类型' },
  { value: 'dashboard', label: '看板' },
  { value: 'chart', label: '图表' },
  { value: 'metric', label: '指标' },
  { value: 'dimension', label: '维度' },
];

interface OverviewData {
  by_domain: Record<string, { total: number; translated: number; missing: number }>;
  total: number;
  translated: number;
  missing: number;
  glossary_total: number;
  glossary_active: number;
  can_manage: boolean;
  max_batch: number;
}

interface I18nItem {
  key: string;
  domain: string;
  domain_label: string;
  resource_id: number;
  resource_name: string;
  parent_name: string;
  field_label: string;
  zh: string;
  en: string;
  domain_perm_ok: boolean;
}

interface BatchResult {
  total: number;
  succeeded: number;
  failed: number;
  results: { key: string; ok: boolean; error: string }[];
}

interface GlossaryItem {
  id: number;
  zh_term: string;
  en_term: string;
  notes: string;
  is_active: number;
  created_at?: string;
  updated_at?: string;
}

type DirtyEntry = { value: string; origin: 'manual' | 'ai' };

interface Notice {
  type: 'success' | 'error' | 'info';
  text: string;
  details?: string[];
}

function errDetail(e: any): string {
  const d = e?.response?.data?.detail;
  if (typeof d === 'string' && d.trim()) return d;
  if (Array.isArray(d) && d.length) {
    return d.map((x) => (typeof x === 'string' ? x : x?.msg || JSON.stringify(x))).join('；');
  }
  return String(e?.message || '请求失败，请稍后重试');
}

function rowLabel(it?: I18nItem): string {
  if (!it) return '条目';
  return it.parent_name && it.parent_name !== it.resource_name
    ? `${it.parent_name} / ${it.resource_name}（${it.field_label}）`
    : `${it.resource_name}（${it.field_label}）`;
}

export default function I18nManagementPage() {
  const canManagePerm = useHasPerm('i18n:manage');
  const [tab, setTab] = useState<'texts' | 'glossary'>('texts');

  const [overview, setOverview] = useState<OverviewData | null>(null);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const canManage = canManagePerm && (overview ? overview.can_manage : true);
  const maxBatch = overview?.max_batch || 100;

  const [domain, setDomain] = useState('all');
  const [search, setSearch] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [onlyMissing, setOnlyMissing] = useState(false);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);

  const [items, setItems] = useState<I18nItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  // 未保存草稿（跨页保留）：origin='manual' 的人工输入在 AI 起草时受保护不被覆盖
  const [dirty, setDirty] = useState<Record<string, DirtyEntry>>({});
  const [selected, setSelected] = useState<string[]>([]);
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busyAction, setBusyAction] = useState<'' | 'save' | 'ai' | 'export' | 'import'>('');
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // 术语表状态
  const [gItems, setGItems] = useState<GlossaryItem[]>([]);
  const [gLoading, setGLoading] = useState(false);
  const [gError, setGError] = useState<string | null>(null);
  const [gSearch, setGSearch] = useState('');
  const [debouncedGSearch, setDebouncedGSearch] = useState('');
  const [gActiveOnly, setGActiveOnly] = useState(false);
  const [newG, setNewG] = useState({ zh_term: '', en_term: '', notes: '' });
  const [gNotice, setGNotice] = useState<Notice | null>(null);
  const [gBusy, setGBusy] = useState(false);

  useEffect(() => {
    const timer = setTimeout(() => { setDebouncedSearch(search.trim()); setPage(1); }, 300);
    return () => clearTimeout(timer);
  }, [search]);

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedGSearch(gSearch.trim()), 300);
    return () => clearTimeout(timer);
  }, [gSearch]);

  const loadOverview = useCallback(async () => {
    try {
      const { data } = await client.get('/i18n-admin/overview');
      setOverview(data);
      setOverviewError(null);
    } catch (e: any) {
      setOverviewError(errDetail(e));
    }
  }, []);

  const loadItems = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const { data } = await client.get('/i18n-admin/items', {
        params: { domain, search: debouncedSearch, only_missing: onlyMissing, page, size: pageSize },
      });
      const list: I18nItem[] = Array.isArray(data?.items) ? data.items : [];
      const nextTotal = Number(data?.total || 0);
      const maxPage = Math.max(1, Math.ceil(nextTotal / pageSize));
      if (page > maxPage) { setPage(maxPage); return; }
      setItems(list);
      setTotal(nextTotal);
    } catch (e: any) {
      setItems([]);
      setTotal(0);
      setLoadError(errDetail(e));
    } finally {
      setLoading(false);
    }
  }, [domain, debouncedSearch, onlyMissing, page, pageSize]);

  const loadGlossary = useCallback(async () => {
    setGLoading(true);
    setGError(null);
    try {
      const { data } = await client.get('/i18n-admin/glossary', {
        params: { active_only: gActiveOnly, search: debouncedGSearch },
      });
      setGItems(Array.isArray(data?.items) ? data.items : []);
    } catch (e: any) {
      setGItems([]);
      setGError(errDetail(e));
    } finally {
      setGLoading(false);
    }
  }, [gActiveOnly, debouncedGSearch]);

  useEffect(() => { void loadOverview(); }, [loadOverview]);
  useEffect(() => { if (tab === 'texts') void loadItems(); }, [tab, loadItems]);
  useEffect(() => { if (tab === 'glossary') void loadGlossary(); }, [tab, loadGlossary]);

  const setManualDraft = (it: I18nItem, value: string) => {
    setDirty((prev) => {
      const next = { ...prev };
      if (value === it.en) delete next[it.key];
      else next[it.key] = { value, origin: 'manual' };
      return next;
    });
  };

  const toggleSelect = (key: string, checked: boolean) => {
    setSelected((prev) => (checked ? (prev.includes(key) ? prev : [...prev, key]) : prev.filter((k) => k !== key)));
  };

  const handleSaveDirty = async () => {
    const entries = Object.entries(dirty).map(([key, d]) => ({ key, en: d.value }));
    if (!entries.length) {
      setNotice({ type: 'info', text: '当前没有未保存的修改。' });
      return;
    }
    if (entries.length > maxBatch) {
      setNotice({
        type: 'error',
        text: `单次最多保存 ${maxBatch} 条，当前未保存草稿共 ${entries.length} 条。请先筛选条件缩小范围分批保存（系统不会静默截断丢弃条目）。`,
      });
      return;
    }
    setBusyAction('save');
    try {
      const { data } = await client.put('/i18n-admin/batch-save', { items: entries });
      const report: BatchResult = data;
      const byKey = new Map(items.map((it) => [it.key, it] as const));
      const failedList: string[] = [];
      for (const r of report.results || []) {
        if (!r.ok) failedList.push(`${rowLabel(byKey.get(r.key))}：${r.error || '未写入'}`);
      }
      const okKeys = new Set((report.results || []).filter((r) => r.ok).map((r) => r.key));
      setDirty((prev) => {
        const next = { ...prev };
        for (const k of okKeys) delete next[k];
        return next;
      });
      setSelected((prev) => prev.filter((k) => !okKeys.has(k)));
      setRowErrors((prev) => {
        const next = { ...prev };
        for (const r of report.results || []) {
          if (r.ok) delete next[r.key];
          else next[r.key] = r.error || '未写入';
        }
        return next;
      });
      if (report.failed === 0) {
        setNotice({ type: 'success', text: `已保存 ${report.succeeded} 条英文译文。看板编辑器与字典页的就地英文位会同步显示同一份值。` });
      } else {
        setNotice({
          type: 'error',
          text: `保存完成：成功 ${report.succeeded} 条，失败 ${report.failed} 条。失败行已保留未保存草稿，可修正后重试。`,
          details: failedList,
        });
      }
      await Promise.all([loadOverview(), loadItems()]);
    } catch (e: any) {
      setNotice({ type: 'error', text: `批量保存失败：${errDetail(e)}` });
    } finally {
      setBusyAction('');
    }
  };

  const handleAiDraft = async () => {
    const keys = selected.slice();
    if (!keys.length) {
      setNotice({ type: 'info', text: '请先勾选需要 AI 起草英文的条目（建议勾选“只看缺英文”后全选当前页）。' });
      return;
    }
    if (keys.length > maxBatch) {
      setNotice({ type: 'error', text: `单次 AI 起草最多 ${maxBatch} 条，当前勾选 ${keys.length} 条，请分批勾选（不会截断丢弃）。` });
      return;
    }
    setBusyAction('ai');
    try {
      const { data } = await client.post('/i18n-admin/ai-draft', { keys });
      const drafts: Record<string, string> = data?.drafts || {};
      const missing: string[] = Array.isArray(data?.missing) ? data.missing : [];
      const invalid: string[] = Array.isArray(data?.invalid) ? data.invalid : [];
      let applied = 0;
      let skippedManual = 0;
      const nextDirty = { ...dirty };
      for (const [k, v] of Object.entries(drafts)) {
        const existing = nextDirty[k];
        if (existing && existing.origin === 'manual') { skippedManual += 1; continue; }
        nextDirty[k] = { value: v, origin: 'ai' };
        applied += 1;
      }
      setDirty(nextDirty);
      // 已生成草稿的移出勾选，避免再次点击时误报“跳过”；跳过的行保持勾选便于用户查看
      setSelected((prev) => prev.filter((k) => !(k in drafts) || (dirty[k]?.origin === 'manual')));
      const extra: string[] = [];
      if (skippedManual) extra.push(`跳过 ${skippedManual} 条你手工改过但未保存的译文（未被 AI 覆盖）`);
      if (missing.length) extra.push(`${missing.length} 条模型未给出有效英文（可重新起草或手工填写）`);
      if (invalid.length) extra.push(`${invalid.length} 条无效或已不存在的条目未生成草稿`);
      setNotice({
        type: missing.length || invalid.length ? 'info' : 'success',
        text: `AI 起草完成（模型 ${data?.model || '默认模型'}）：已填入 ${applied} 条草稿，尚未写入数据库，请确认后点击「保存修改」。`
          + (extra.length ? ` ${extra.join('；')}。` : ''),
      });
    } catch (e: any) {
      const status = e?.response?.status;
      const detail = errDetail(e);
      if (status === 503) {
        setNotice({ type: 'error', text: `AI 起草已中止：术语表读取失败，系统不会静默回退到代码内置术语。请检查术语表后重试。原因：${detail}` });
      } else if (status === 502) {
        setNotice({ type: 'error', text: `AI 起草失败（模型未返回有效译文，未生成草稿也未写库）：${detail}` });
      } else {
        setNotice({ type: 'error', text: `AI 起草请求失败：${detail}` });
      }
    } finally {
      setBusyAction('');
    }
  };

  const handleExport = async () => {
    setBusyAction('export');
    try {
      const res = await client.get('/i18n-admin/export', {
        params: { domain, search: debouncedSearch, only_missing: onlyMissing },
        responseType: 'blob',
      });
      const blob = new Blob([res.data], { type: 'text/csv;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'i18n_translations.csv';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      setNotice({ type: 'success', text: '已按当前筛选导出 CSV（带 UTF-8 BOM，可直接用表格软件打开编辑 en 列后再导入）。' });
    } catch (e: any) {
      setNotice({ type: 'error', text: `导出 CSV 失败：${errDetail(e)}` });
    } finally {
      setBusyAction('');
    }
  };

  const handleImportFile = async (file: File | undefined) => {
    if (!file) return;
    setBusyAction('import');
    try {
      const text = await file.text();
      const nonEmptyLines = text.replace(/^\ufeff/, '').split(/\r?\n/).filter((l) => l.trim().length > 0);
      const approxRows = Math.max(0, nonEmptyLines.length - 1);
      if (approxRows > maxBatch) {
        setNotice({
          type: 'error',
          text: `单次导入最多 ${maxBatch} 条，该文件约有 ${approxRows} 行数据，请拆成多个文件分批导入（未上传服务端）。`,
        });
        return;
      }
      const { data } = await client.post('/i18n-admin/import', { csv_text: text });
      const report: BatchResult = data;
      if (report.failed === 0) {
        setNotice({ type: 'success', text: `CSV 导入完成：成功写入 ${report.succeeded} 条译文。` });
      } else {
        const details = (report.results || [])
          .filter((r) => !r.ok)
          .map((r) => {
            const found = items.find((it) => it.key === r.key);
            return `${found ? rowLabel(found) : r.key || '未知行'}：${r.error || '未写入'}`;
          });
        setNotice({
          type: 'error',
          text: `CSV 导入部分完成：成功 ${report.succeeded} 条，失败 ${report.failed} 条（失败条目未写入，其余已生效）。`,
          details,
        });
      }
      await Promise.all([loadOverview(), loadItems()]);
    } catch (e: any) {
      setNotice({ type: 'error', text: `CSV 导入失败（未写入任何条目）：${errDetail(e)}` });
    } finally {
      setBusyAction('');
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  };

  const handleCreateGlossary = async () => {
    if (!newG.zh_term.trim() || !newG.en_term.trim()) {
      setGNotice({ type: 'error', text: '中文术语与英文标准译法均不能为空。' });
      return;
    }
    setGBusy(true);
    try {
      await client.post('/i18n-admin/glossary', {
        zh_term: newG.zh_term.trim(),
        en_term: newG.en_term.trim(),
        notes: newG.notes.trim(),
      });
      setNewG({ zh_term: '', en_term: '', notes: '' });
      setGNotice({ type: 'success', text: '已新增术语，后续 AI 起草会按此标准译法约束。' });
      await Promise.all([loadGlossary(), loadOverview()]);
    } catch (e: any) {
      setGNotice({ type: 'error', text: `新增术语失败：${errDetail(e)}` });
    } finally {
      setGBusy(false);
    }
  };

  const handleUpdateGlossary = async (id: number, payload: Partial<GlossaryItem>) => {
    try {
      await client.put(`/i18n-admin/glossary/${id}`, payload);
      setGNotice(null);
      await Promise.all([loadGlossary(), loadOverview()]);
      return true;
    } catch (e: any) {
      setGNotice({ type: 'error', text: `保存术语失败：${errDetail(e)}` });
      return false;
    }
  };

  const handleDeleteGlossary = async (item: GlossaryItem) => {
    if (!window.confirm(`确认删除术语「${item.zh_term} → ${item.en_term}」？删除后 AI 起草不再使用该约束。`)) return;
    try {
      await client.delete(`/i18n-admin/glossary/${item.id}`);
      await Promise.all([loadGlossary(), loadOverview()]);
    } catch (e: any) {
      setGNotice({ type: 'error', text: `删除术语失败：${errDetail(e)}` });
    }
  };

  const dirtyCount = Object.keys(dirty).length;
  const selectedSet = new Set(selected);
  const selectableItems = items.filter((it) => it.domain_perm_ok);
  const allPageSelected = selectableItems.length > 0 && selectableItems.every((it) => selectedSet.has(it.key));
  const coverage = overview && overview.total > 0 ? Math.round((overview.translated / overview.total) * 100) : 0;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold">多语言管理</h1>
          <p className="text-sm text-muted-foreground mt-1">
            与看板编辑器「英文名称/英文标题/英文说明」及指标维度字典「英文展示名/英文枚举标签」共用同一份译文数据：
            两边深合并保存、互不覆盖；英文枚举只改图例/表头等显示文字，不改变筛选、下钻和取数使用的原始值。
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => { void loadOverview(); if (tab === 'texts') void loadItems(); else void loadGlossary(); }}>
          <RefreshCw className="h-3.5 w-3.5 mr-1" />刷新
        </Button>
      </div>

      {overviewError && (
        <div className="rounded-md border border-red-300 bg-red-50 p-3 text-sm text-red-700" role="alert">
          盘点统计加载失败：{overviewError}（请确认已执行多语言迁移并授予 i18n:read 权限）
        </div>
      )}

      {overview && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          <div className="rounded-lg border bg-card p-3">
            <div className="text-xs text-muted-foreground">可翻译文案条目</div>
            <div className="text-2xl font-semibold mt-1">{overview.total}</div>
            <div className="text-xs text-muted-foreground mt-1">缺失英文 {overview.missing} 条</div>
          </div>
          <div className="rounded-lg border bg-card p-3">
            <div className="text-xs text-muted-foreground">英文覆盖率</div>
            <div className="text-2xl font-semibold mt-1">{coverage}%</div>
            <div className="text-xs text-muted-foreground mt-1">已配置英文 {overview.translated} 条</div>
          </div>
          <div className="rounded-lg border bg-card p-3">
            <div className="text-xs text-muted-foreground">术语对照表（AI 起草约束）</div>
            <div className="text-2xl font-semibold mt-1">{overview.glossary_active} / {overview.glossary_total}</div>
            <div className="text-xs text-muted-foreground mt-1">启用条数 / 总条数</div>
          </div>
          <div className="rounded-lg border bg-card p-3">
            <div className="text-xs text-muted-foreground">分域覆盖情况</div>
            <div className="mt-1 space-y-0.5 text-xs">
              {DOMAIN_OPTIONS.filter((d) => d.value !== 'all').map((d) => {
                const b = overview.by_domain?.[d.value];
                return (
                  <div key={d.value} className="flex justify-between">
                    <span>{d.label}</span>
                    <span className="text-muted-foreground">{b ? `${b.translated}/${b.total}` : '-'}</span>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      )}

      {!canManage && (
        <div className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-800">
          当前账号只有查看权限（i18n:read）：可以查看盘点、导出 CSV 和浏览术语表；批量保存、AI 起草、导入与术语修改需 i18n:manage。
        </div>
      )}

      <div className="flex gap-2 border-b">
        <button
          type="button"
          data-testid="tab-texts"
          onClick={() => setTab('texts')}
          className={`px-4 py-2 text-sm font-medium border-b-2 -mb-px ${tab === 'texts' ? 'border-primary text-primary' : 'border-transparent text-muted-foreground'}`}
        >文案翻译</button>
        <button
          type="button"
          data-testid="tab-glossary"
          onClick={() => setTab('glossary')}
          className={`px-4 py-2 text-sm font-medium border-b-2 -mb-px ${tab === 'glossary' ? 'border-primary text-primary' : 'border-transparent text-muted-foreground'}`}
        >术语表（{overview ? overview.glossary_active : '-'} 条启用）</button>
      </div>

      {tab === 'texts' && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-3 rounded-lg border bg-card p-3">
            <div className="w-40">
              <Select value={domain} onValueChange={(v) => { setDomain(v); setPage(1); }}>
                <SelectTrigger aria-label="按类型筛选"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {DOMAIN_OPTIONS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
            <Input
              data-testid="i18n-search"
              className="w-64"
              placeholder="搜索中文原文、英文译文或看板/图表名称…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            <label className="flex items-center gap-2 text-sm cursor-pointer">
              <input
                type="checkbox"
                data-testid="i18n-only-missing"
                checked={onlyMissing}
                onChange={(e) => { setOnlyMissing(e.target.checked); setPage(1); }}
                className="h-4 w-4 rounded border-input"
              />
              只看缺英文
            </label>
            <span className="ml-auto text-xs text-muted-foreground">
              筛选后共 {total} 条 · 单次最多处理 {maxBatch} 条
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              data-testid="i18n-ai-draft"
              disabled={!canManage || busyAction !== ''}
              onClick={() => void handleAiDraft()}
            >
              <Sparkles className="h-3.5 w-3.5 mr-1" />
              {busyAction === 'ai' ? 'AI 起草中…' : `AI 起草英文（已选 ${selected.length}）`}
            </Button>
            <Button
              size="sm"
              data-testid="i18n-save-dirty"
              disabled={!canManage || busyAction !== '' || dirtyCount === 0}
              onClick={() => void handleSaveDirty()}
            >
              <Save className="h-3.5 w-3.5 mr-1" />
              {busyAction === 'save' ? '保存中…' : `保存修改（${dirtyCount}）`}
            </Button>
            {dirtyCount > 0 && (
              <Button size="sm" variant="ghost" disabled={busyAction !== ''} onClick={() => setDirty({})}>
                放弃未保存草稿
              </Button>
            )}
            <div className="ml-auto flex items-center gap-2">
              <Button size="sm" variant="outline" disabled={busyAction !== ''} onClick={() => void handleExport()}>
                <Download className="h-3.5 w-3.5 mr-1" />{busyAction === 'export' ? '导出中…' : '导出 CSV'}
              </Button>
              <Button
                size="sm"
                variant="outline"
                data-testid="i18n-import-trigger"
                disabled={!canManage || busyAction !== ''}
                onClick={() => fileInputRef.current?.click()}
              >
                <Upload className="h-3.5 w-3.5 mr-1" />导入 CSV
              </Button>
              <input
                ref={fileInputRef}
                type="file"
                accept=".csv,text/csv"
                className="hidden"
                data-testid="i18n-csv-file"
                onChange={(e) => void handleImportFile(e.target.files?.[0])}
              />
            </div>
          </div>

          {notice && (
            <div
              data-testid="i18n-notice"
              data-tone={notice.type}
              role={notice.type === 'error' ? 'alert' : 'status'}
              className={`rounded-md border p-3 text-sm ${notice.type === 'error' ? 'border-red-300 bg-red-50 text-red-700' : notice.type === 'success' ? 'border-green-300 bg-green-50 text-green-800' : 'border-blue-300 bg-blue-50 text-blue-800'}`}
            >
              <div className="flex items-start justify-between gap-2">
                <span>{notice.text}</span>
                <button type="button" className="text-xs underline shrink-0" onClick={() => setNotice(null)}>关闭</button>
              </div>
              {notice.details && notice.details.length > 0 && (
                <ul className="mt-2 list-disc pl-5 space-y-1 text-xs" data-testid="i18n-notice-details">
                  {notice.details.map((d, i) => <li key={i}>{d}</li>)}
                </ul>
              )}
            </div>
          )}

          {loadError && (
            <div className="rounded-md border border-red-300 bg-red-50 p-3 text-sm text-red-700" role="alert" data-testid="i18n-load-error">
              文案盘点加载失败：{loadError}
              <Button size="sm" variant="outline" className="ml-3" onClick={() => void loadItems()}>重试</Button>
            </div>
          )}

          <div className="rounded-lg border bg-card overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="bg-muted/50 text-xs text-muted-foreground">
                <tr>
                  <th className="p-2.5 w-10 text-left">
                    <input
                      type="checkbox"
                      aria-label="全选当前页可编辑项"
                      checked={allPageSelected}
                      onChange={(e) => {
                        if (e.target.checked) setSelected((prev) => Array.from(new Set([...prev, ...selectableItems.map((it) => it.key)])));
                        else {
                          const pageKeys = new Set(selectableItems.map((it) => it.key));
                          setSelected((prev) => prev.filter((k) => !pageKeys.has(k)));
                        }
                      }}
                    />
                  </th>
                  <th className="p-2.5 text-left w-20">类型</th>
                  <th className="p-2.5 text-left w-64">资源与字段</th>
                  <th className="p-2.5 text-left w-56">中文原文</th>
                  <th className="p-2.5 text-left">英文译文（en-US，留空保存即清除英文覆盖）</th>
                  <th className="p-2.5 text-left w-32">状态</th>
                </tr>
              </thead>
              <tbody>
                {loading ? (
                  <tr><td colSpan={6} className="p-8 text-center text-muted-foreground">加载中…</td></tr>
                ) : items.length === 0 ? (
                  <tr><td colSpan={6} className="p-8 text-center text-muted-foreground">当前筛选条件下没有文案条目</td></tr>
                ) : items.map((it, idx) => {
                  const isDirty = it.key in dirty;
                  const shownValue = isDirty ? dirty[it.key].value : it.en;
                  const permTitle = '原域编辑权限要求：看板/图表需为看板属主或管理员；指标/维度需字典管理权限（metrics:manage）';
                  return (
                    <tr key={it.key} data-key={it.key} className={`border-t ${it.domain_perm_ok ? '' : 'bg-muted/30'}`}>
                      <td className="p-2.5 align-top">
                        <input
                          type="checkbox"
                          data-testid={`i18n-check-${idx}`}
                          checked={selectedSet.has(it.key)}
                          disabled={!it.domain_perm_ok || !canManage}
                          title={it.domain_perm_ok ? '勾选后可批量 AI 起草' : permTitle}
                          aria-label={`选择 ${rowLabel(it)}`}
                          onChange={(e) => toggleSelect(it.key, e.target.checked)}
                        />
                      </td>
                      <td className="p-2.5 align-top"><Badge variant="outline">{it.domain_label}</Badge></td>
                      <td className="p-2.5 align-top">
                        {it.parent_name && it.parent_name !== it.resource_name && (
                          <div className="text-xs text-muted-foreground">{it.parent_name}</div>
                        )}
                        <div className="font-medium break-words">{it.resource_name}</div>
                        <div className="text-xs text-muted-foreground mt-0.5">{it.field_label}</div>
                      </td>
                      <td className="p-2.5 align-top break-words whitespace-pre-wrap">{it.zh}</td>
                      <td className="p-2.5 align-top">
                        <Input
                          data-testid={`i18n-en-${idx}`}
                          value={shownValue}
                          disabled={!canManage || !it.domain_perm_ok}
                          placeholder="输入英文译文（留空保存将删除该英文覆盖并回落中文）"
                          onChange={(e) => setManualDraft(it, e.target.value)}
                        />
                        {isDirty && (
                          <div className="text-xs text-amber-600 mt-1">
                            未保存修改{dirty[it.key].origin === 'ai' ? '（AI 起草，待确认保存）' : ''}
                          </div>
                        )}
                        {rowErrors[it.key] && (
                          <div className="text-xs text-red-600 mt-1" data-testid={`i18n-row-error-${idx}`}>
                            {rowErrors[it.key]}
                          </div>
                        )}
                      </td>
                      <td className="p-2.5 align-top text-xs">
                        {!it.domain_perm_ok ? (
                          <span className="text-amber-700" title={permTitle}>无原域编辑权限</span>
                        ) : shownValue.trim() ? (
                          <span className="text-green-700">已有英文</span>
                        ) : (
                          <span className="text-muted-foreground">回落中文</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          <PaginationBar
            page={page}
            pageSize={pageSize}
            total={total}
            onChange={(p) => setPage(p)}
            onPageSizeChange={(s) => { setPageSize(s); setPage(1); }}
            pageSizeOptions={[20, 50, 100]}
            busy={loading}
          />
        </div>
      )}

      {tab === 'glossary' && (
        <div className="space-y-3">
          {gNotice && (
            <div
              data-testid="glossary-notice"
              role={gNotice.type === 'error' ? 'alert' : 'status'}
              className={`rounded-md border p-3 text-sm ${gNotice.type === 'error' ? 'border-red-300 bg-red-50 text-red-700' : 'border-green-300 bg-green-50 text-green-800'}`}
            >
              {gNotice.text}
            </div>
          )}

          {canManage && (
            <div className="rounded-lg border bg-card p-4 space-y-3">
              <div className="text-sm font-medium">新增术语对照（约束 AI 起草同词同译）</div>
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                <Input
                  data-testid="glossary-new-zh"
                  placeholder="中文术语，如：活跃设备"
                  value={newG.zh_term}
                  onChange={(e) => setNewG({ ...newG, zh_term: e.target.value })}
                />
                <Input
                  data-testid="glossary-new-en"
                  placeholder="英文标准译法，如：Active Devices"
                  value={newG.en_term}
                  onChange={(e) => setNewG({ ...newG, en_term: e.target.value })}
                />
                <Input
                  data-testid="glossary-new-notes"
                  placeholder="语境说明（可选）"
                  value={newG.notes}
                  onChange={(e) => setNewG({ ...newG, notes: e.target.value })}
                />
              </div>
              <Button size="sm" disabled={gBusy} onClick={() => void handleCreateGlossary()}>
                <Plus className="h-3.5 w-3.5 mr-1" />新增术语
              </Button>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-3">
            <Input
              className="w-72"
              placeholder="搜索中文、英文或语境说明…"
              value={gSearch}
              onChange={(e) => setGSearch(e.target.value)}
            />
            <label className="flex items-center gap-2 text-sm cursor-pointer">
              <Switch checked={gActiveOnly} onCheckedChange={setGActiveOnly} />只看启用
            </label>
            <Button size="sm" variant="outline" onClick={() => void loadGlossary()}>
              <RefreshCw className="h-3.5 w-3.5 mr-1" />刷新术语
            </Button>
          </div>

          {gError && (
            <div className="rounded-md border border-red-300 bg-red-50 p-3 text-sm text-red-700" role="alert">
              术语表读取失败：{gError}（AI 起草在术语表恢复前会被服务端显式中止，不会静默回退内置术语）
            </div>
          )}

          <div className="rounded-lg border bg-card overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="bg-muted/50 text-xs text-muted-foreground">
                <tr>
                  <th className="p-2.5 text-left">中文术语</th>
                  <th className="p-2.5 text-left">英文标准译法</th>
                  <th className="p-2.5 text-left">语境说明</th>
                  <th className="p-2.5 text-left w-24">启用</th>
                  <th className="p-2.5 text-left w-36">操作</th>
                </tr>
              </thead>
              <tbody>
                {gLoading ? (
                  <tr><td colSpan={5} className="p-8 text-center text-muted-foreground">加载中…</td></tr>
                ) : gItems.length === 0 ? (
                  <tr><td colSpan={5} className="p-8 text-center text-muted-foreground">没有匹配的术语条目</td></tr>
                ) : gItems.map((g) => (
                  <GlossaryRow
                    key={g.id}
                    item={g}
                    canManage={canManage}
                    onSave={(payload) => handleUpdateGlossary(g.id, payload)}
                    onDelete={() => void handleDeleteGlossary(g)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

function GlossaryRow({
  item, canManage, onSave, onDelete,
}: {
  item: GlossaryItem;
  canManage: boolean;
  onSave: (payload: Partial<GlossaryItem>) => Promise<boolean>;
  onDelete: () => void;
}) {
  const [draft, setDraft] = useState({ zh_term: item.zh_term, en_term: item.en_term, notes: item.notes || '' });
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setDraft({ zh_term: item.zh_term, en_term: item.en_term, notes: item.notes || '' });
  }, [item.zh_term, item.en_term, item.notes]);

  const dirtyRow = draft.zh_term !== item.zh_term || draft.en_term !== item.en_term || draft.notes !== (item.notes || '');

  return (
    <tr className="border-t" data-testid={`glossary-row-${item.id}`}>
      <td className="p-2">
        <Input value={draft.zh_term} disabled={!canManage} onChange={(e) => setDraft({ ...draft, zh_term: e.target.value })} />
      </td>
      <td className="p-2">
        <Input value={draft.en_term} disabled={!canManage} onChange={(e) => setDraft({ ...draft, en_term: e.target.value })} />
      </td>
      <td className="p-2">
        <Input value={draft.notes} disabled={!canManage} onChange={(e) => setDraft({ ...draft, notes: e.target.value })} />
      </td>
      <td className="p-2">
        <Switch
          checked={item.is_active === 1}
          disabled={!canManage}
          aria-label={`启停术语 ${item.zh_term}`}
          onCheckedChange={(checked) => { void onSave({ is_active: checked ? 1 : 0 }); }}
        />
      </td>
      <td className="p-2">
        <div className="flex items-center gap-1.5">
          <Button
            size="sm"
            variant="outline"
            disabled={!canManage || !dirtyRow || saving}
            onClick={async () => {
              setSaving(true);
              await onSave({ zh_term: draft.zh_term, en_term: draft.en_term, notes: draft.notes });
              setSaving(false);
            }}
          >保存</Button>
          <Button size="sm" variant="ghost" disabled={!canManage} onClick={onDelete} title="删除该术语">
            <Trash2 className="h-3.5 w-3.5" />
          </Button>
        </div>
      </td>
    </tr>
  );
}
