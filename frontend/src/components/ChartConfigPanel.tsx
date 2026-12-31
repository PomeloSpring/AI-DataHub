import { useState, useCallback, useEffect, useMemo, useRef } from 'react';
import { toast } from '@/lib/toast';
import { Settings, Database, Link, Plus, Trash2, ExternalLink, AlertTriangle, Play } from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { CHART_TYPES, ChartIcon } from './DashboardChart';
import {
  TABLE_VALUE_PAGE_SIZES, hiddenColumnsOf, kpiConfigOf, pageSizeOf, type KpiDisplayConfig,
} from '@/lib/dashboardDesign';
import { isDemoChart } from '@/lib/dashboardDemo';
import { applyFieldFormats } from '@/lib/fieldFormat';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { Slider } from '@/components/ui/slider';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogFooter } from '@/components/ui/dialog';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { SearchSelect } from '@/components/ui/search-select';
import { DATASET_KIND_LABELS, datasetPreviewPayload, datasetSearchText } from '@/lib/datasetPickerFilter';
import { ScrollArea } from '@/components/ui/scroll-area';
import { Separator } from '@/components/ui/separator';
import { Textarea } from '@/components/ui/textarea';
import { Badge } from '@/components/ui/badge';
import client from '../api/client';
import { useTranslation } from 'react-i18next';
import { configTextEn } from '@/lib/i18nValue';

interface ChartConfigPanelProps {
  open: boolean;
  chart: any;
  onClose: () => void;
  onSave: (config: any) => void | Promise<void>;
}

/** 预览样本上限：看数用，不是导出；真取数仍走图表刷新（带看板参数与分页） */
const PREVIEW_ROWS = 20;
const NONE_COL = '__none__';
const AUTO_COL = '__auto__';
const TONE_OPTIONS = [
  { value: 'blue', label: '蓝' }, { value: 'green', label: '绿' }, { value: 'amber', label: '琥珀' },
  { value: 'red', label: '红' }, { value: 'purple', label: '紫' }, { value: 'slate', label: '灰' },
];

const CHART_COLORS = [
  '#5470c6', '#91cc75', '#fac858', '#ee6666', '#73c0de',
  '#3ba272', '#fc8452', '#9a60b4', '#ea7ccc', '#48b8d0',
  '#f7c5a0', '#d4a4eb', '#a3d4f7', '#b8e6b8', '#ffd700',
];

export default function ChartConfigPanel({ open, chart, onClose, onSave }: ChartConfigPanelProps) {
  const { t } = useTranslation(['ui', 'ui']);
  const [config, setConfig] = useState<any>({});
  // 双语：config.title 英文覆盖（G2 内标题；画布卡片标题 chart.name 的英文在 PropertyPanel「英文名称」配）；
  // 英文界面的中文标题回落由后端 localize_text_overlay 处理，不静默换语言。
  const [i18nTitleEn, setI18nTitleEn] = useState<string>('');
  const [i18nDescEn, setI18nDescEn] = useState<string>('');
  const semantic = chart?.query_source === 'semantic' || !!chart?.semantic_query;
  const [saving, setSaving] = useState(false);
  const saveLock = useRef(false);
  // 取数口径属于数据集（2026-11-06 拍板）：本面板不再录入/执行 SQL，只能从
  // 「角色权限 → 数据集」清单里选一个数据集（清单与组件库「数据集」页同一接口）。
  const [datasets, setDatasets] = useState<any[]>([]);
  const [datasetsLoading, setDatasetsLoading] = useState(false);
  const [datasetsError, setDatasetsError] = useState('');
  const [datasetId, setDatasetId] = useState<number>(0);
  // 查看数据：走数据集预览入口（`POST /datasets/{id}/preview` → query_dataset），
  // 服务端编译口径 + 角色权限/RLS/敏感屏蔽全部施加，本面板仍不录入也不执行 SQL。
  const [preview, setPreview] = useState<{ columns: string[]; rows: any[] } | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState('');
  const [dashboardsList, setDashboardsList] = useState<any[]>([]);
  const navigate = useNavigate();

  const loadDatasets = useCallback(() => {
    setDatasetsLoading(true);
    setDatasetsError('');
    // 清单唯一数据源 = /datasets/（后端按角色授权裁决, 与组件库「数据集」页同一口径）：
    // 不得在本面板另拼一份"能挂哪些数据集"的判断（那会出现清单里看不到但能挂上）。
    client.get('/datasets/').then(({ data }) => {
      setDatasets(Array.isArray(data?.items) ? data.items : []);
    }).catch(() => {
      // 清单拉不到不能退成"没有数据集"（那会被读成业务结论），也不能在看不见清单时
      // 让用户保存（静默丢绑挂）：显式报错 + 可重试
      setDatasets([]);
      setDatasetsError('数据集清单加载失败，请重试；未加载清单时无法改挂数据集。');
    }).finally(() => setDatasetsLoading(false));
  }, []);

  // Load datasets and sync from chart prop on open
  useEffect(() => {
    if (open) {
      // 英文界面下后端已把 config.title/description 覆盖成英文、原中文存 config_zh：
      // 中文事实源输入框必须绑 config_zh，防止把英文保存回中文列。
      const chartConfig = (chart?.config_zh && typeof chart.config_zh === 'object') ? chart.config_zh : (chart?.config || {});
      setConfig(chartConfig);
      setI18nTitleEn(configTextEn(chart, 'title'));
      setI18nDescEn(configTextEn(chart, 'description'));
      setDatasetId(String(chart?.source_type) === 'dataset' ? Number(chart?.source_id || 0) : 0);
      // 上一张图的样本不能跟着面板“留着”，否则看起来像这张图的数据
      setPreview(null);
      setPreviewError('');

      if (!semantic) loadDatasets();

      // Load dashboards list for drill-through link config
      client.get('/dashboard/').then(({ data }) => {
        setDashboardsList(data);
      }).catch(() => {});
    }
  }, [open, chart, semantic, loadDatasets]);

  // 换数据集就丢掉上一份样本，避免“看着是新数据集的数据，其实是旧响应”
  useEffect(() => { setPreview(null); setPreviewError(''); }, [datasetId]);

  /** 预览当前所选数据集的样本行：口径由服务端编译，权限/RLS/敏感屏蔽照旧施加 */
  const runPreview = useCallback(async () => {
    if (!datasetId) { setPreviewError('请先选择数据集'); return; }
    setPreviewLoading(true);
    setPreviewError('');
    setPreview(null);
    try {
      // 只给行数上限，不塞字段映射（实测：SQL 型传字段会编译出非法 SQL，见 datasetPreviewPayload）
      // 选源只给业务名（护栏 §7）：钉了就按钉的那个预览，未钉不注入（交服务端定源）
      const payload: Record<string, any> = datasetPreviewPayload(PREVIEW_ROWS);
      if (config.datasource) payload.datasource = String(config.datasource);
      const { data } = await client.post(`/datasets/${datasetId}/preview`, payload);
      // 显示格式随结果下发（数据集声明），预览表与看板渲染走同一实现，
      // 避免"配置面板里还是 T00:00:00.000、存进看板就变了"的双口径
      setPreview(applyFieldFormats({
        columns: data.columns || [],
        rows: (data.rows || []).slice(0, PREVIEW_ROWS),
        field_formats: data.field_formats,
      }));
    } catch (e: any) {
      // 服务端回的是业务原因文案（包候选源/口径问题），不得退成“没有数据”冒充结果
      setPreviewError(e?.response?.data?.detail || '预览未完成，请稍后重试或到数据集页核实该数据集是否可取数');
    } finally {
      setPreviewLoading(false);
    }
  }, [datasetId, config.datasource]);

  const selectedDataset = datasets.find(d => Number(d.id) === Number(datasetId)) || null;
  const boundDataset = String(chart?.source_type) === 'dataset' && !!chart?.source_id;
  // 看板级选源（2026-11-12）：当前身份在该数据集上真正可执行的数据源业务名清单
  // （后端 `usable_now` = 可用范围 ∩ 角色授权源，与取数/挂图同一裁决口径，不在前端另判）。
  // 长度 > 1 才给切换器（只有一个源时没得切，渲出来就是空承诺）。
  const sourceScope: string[] = (selectedDataset?.usable_now?.length
    ? selectedDataset.usable_now : selectedDataset?.available_source_names) || [];
  const pinnedSource = String(config.datasource || '');
  const legacySqlChart = !semantic && !!(chart?.sql_query || '').trim()
    && !(chart?.config as any)?.as_bot_design && !isDemoChart({ config });
  // 字段候选：已取数的列 + 数据集声明的字段业务名（选择框不让人手拼列名）
  const columnOptions = useMemo(() => {
    const cols: string[] = [];
    try {
      const cached = chart?.data_cache ? JSON.parse(chart.data_cache) : null;
      (cached?.columns || []).forEach((c: any) => c && cols.push(String(c)));
    } catch { /* 脏缓存不污染候选清单 */ }
    const decl = selectedDataset?.field_config;
    const fields = typeof decl === 'string' ? (() => { try { return JSON.parse(decl); } catch { return []; } })() : decl;
    (Array.isArray(fields) ? fields : []).forEach((f: any) => {
      const name = f?.label || f?.field;
      if (name) cols.push(String(name));
    });
    return Array.from(new Set(cols));
  }, [chart?.data_cache, selectedDataset]);

  const handleSave = useCallback(async () => {
    if (saveLock.current) return;
    if (!semantic && datasetsLoading) { toast.warning('数据集清单尚未加载完成，请稍候再保存'); return; }
    if (!semantic && datasetsError) { toast.error(datasetsError); return; }
    // 数据集图表必须真的挂上一个清单内的数据集（挂不上就报错，不开“保存了但无数据”的空承诺）
    if (!semantic && !datasetId && String(chart?.source_type) === 'dataset') {
      toast.error('请从清单里选择一个数据集（或先把图表改为尚未配数的占位图）');
      return;
    }
    saveLock.current = true; setSaving(true);
    try {
      const updates: any = { ...config, _chart_type: config.chartType || chart?.chart_type };
      // 双语：把 config 文案英文覆盖走 `_i18n` 局部 patch 上送（空串 = 显式删除该英文键），
      // 父层合并进本地完整 chart.i18n，保存时转 diff patch 深合并落库，不动其它键。
      updates._i18n = {
        config: { 'en-US': { title: i18nTitleEn.trim(), description: i18nDescEn.trim() } },
      };
      if (!semantic) updates._dataset_id = datasetId;
      await onSave(updates);
      onClose();
    } catch { toast.error('保存失败，配置已保留，请重试'); }
    finally { saveLock.current = false; setSaving(false); }
  }, [config, i18nTitleEn, i18nDescEn, chart, semantic, datasetId, datasetsLoading, datasetsError, onSave, onClose]);

  const updateConfig = useCallback((key: string, value: any) => {
    setConfig((prev: any) => ({ ...prev, [key]: value }));
  }, []);

  const updateKpi = (key: keyof KpiDisplayConfig, value: string | undefined) => {
    const next: Record<string, any> = { ...(config.kpi || {}) };
    if (value === undefined || value === '') delete next[key];
    else next[key] = value;
    updateConfig('kpi', Object.keys(next).length ? next : undefined);
  };
  const patchListItem = (key: string, list: any[], idx: number, patch: Record<string, any>) =>
    updateConfig(key, list.map((item, i) => (i === idx ? { ...item, ...patch } : item)));
  // 编辑态映射原始数组（不预先用运行期净化器滤掉 field 尚未选的空行，否则点「添加」行会立刻消失）；
  // 已选列不在当前候选清单时也补进下拉选项，避免下拉回显空白。
  const rawList = (v: unknown): Record<string, any>[] => (Array.isArray(v) ? v : []);
  const colOptionsWith = (extra: unknown): string[] => {
    const name = typeof extra === 'string' ? extra.trim() : '';
    return name && !columnOptions.includes(name) ? [...columnOptions, name] : columnOptions;
  };
  const rawCellBadges = rawList(config.cellBadges);
  const rawBadgeFlags = rawList(config.badgeFlagColumns);
  const rawRowFilters = rawList(config.filters);

  // 控件配置唯一入口在右侧属性面板（PropertyPanel），本面板只服务图表；
  // 两处各配一半曾经造成同一 config 的双口径混乱。
  const isWidget = chart?.chart_type?.startsWith('widget_');
  const effectiveType = config.chartType || chart?.chart_type || '';

  if (!chart || isWidget) return null;

  return (
    <Dialog open={open} onOpenChange={value => { if (!value && !saving) onClose(); }}>
      <DialogContent className="max-w-[600px] max-h-[80vh]">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Settings className="h-5 w-5" />
            图表配置 - {chart.name}
          </DialogTitle>
        </DialogHeader>

        <ScrollArea className="h-[500px] pr-4">
          <Tabs defaultValue="basic">
            <TabsList className="w-full">
              <TabsTrigger value="basic" className="flex-1">{t("k_35ff770597")}</TabsTrigger>
              <TabsTrigger value="style" className="flex-1">{t("k_8b52bd0a4b")}</TabsTrigger>
              <TabsTrigger value="axis" className="flex-1">{t("k_65a010caba")}</TabsTrigger>
              {!semantic && <TabsTrigger value="datasource" className="flex-1">{t("k_54b8a90b3c")}</TabsTrigger>}
            </TabsList>

            <TabsContent value="basic" className="space-y-4 mt-4">
              <div className="space-y-2">
                <Label>{t("k_63177e26b4")}</Label>
                <Input
                  placeholder={t("k_4219032f89")}
                  value={config.title || ''}
                  onChange={e => updateConfig('title', e.target.value)}
                />
                {/* 双语：config.title 英文覆盖；留空 = 英文界面回落到中文（后端 localize_text_overlay 记 fallback） */}
                <Label className="text-xs text-muted-foreground">{t('k_65ecec1953')}（config.title）</Label>
                <Input
                  placeholder="Chart title in English (optional)"
                  value={i18nTitleEn}
                  onChange={e => setI18nTitleEn(e.target.value)}
                  aria-label={t('k_65ecec1953')}
                  data-testid="chart-title-en"
                />
                {!i18nTitleEn && (
                  <p className="text-[11px] text-muted-foreground" data-testid="chart-title-en-empty">
                    留空 = 英文界面回落中文；卡片顶部标题的英文名在右侧属性面板「英文名称」设置。
                  </p>
                )}
              </div>

              <div className="space-y-2">
                <Label>副标题 / 卡片说明</Label>
                <Input aria-label="图表副标题" placeholder="显示在嵌入卡片标题下方的口径说明"
                  value={config.description || ''} onChange={e => updateConfig('description', e.target.value)} />
                <Label className="text-xs text-muted-foreground">英文副标题 / Subtitle (EN)</Label>
                <Input aria-label="英文副标题" data-testid="chart-desc-en" placeholder="Subtitle in English (optional)"
                  value={i18nDescEn} onChange={e => setI18nDescEn(e.target.value)} />
              </div>

              <div className="space-y-2">
                <Label>{t("k_e891b46dbb")}</Label>
                <Select value={config.chartType || chart.chart_type || 'bar'} onValueChange={v => updateConfig('chartType', v)}>
                  <SelectTrigger>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {CHART_TYPES.map(ct => (
                      <SelectItem key={ct.value} value={ct.value}>
                        <span className="flex items-center gap-2">
                          <ChartIcon name={ct.icon} className="h-4 w-4" />
                          {ct.label}
                        </span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              <div className="grid grid-cols-2 gap-4">
                <div className="space-y-2">
                  <Label>{t("k_dab17c496b")}</Label>
                  <Input
                    placeholder={t("k_9741bc8c5f")}
                    value={config.xCol || ''}
                    onChange={e => updateConfig('xCol', e.target.value)}
                  />
                </div>
                <div className="space-y-2">
                  <Label>{t("k_eb8f80e661")}</Label>
                  <Input
                    placeholder={t("k_9741bc8c5f")}
                    value={config.yCol || ''}
                    onChange={e => updateConfig('yCol', e.target.value)}
                  />
                </div>
              </div>

              <div className="space-y-2">
                <Label>{t("k_8b9d1d4bf1")}</Label>
                <Input
                  placeholder={t("k_faf4815232")}
                  value={config.groupCol || ''}
                  onChange={e => updateConfig('groupCol', e.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                  💡 分组列用于多维度分组展示，例如：时间为X轴，统计数为Y轴，站点为分组列，则不同站点会用不同颜色的折线显示。
                </p>
              </div>

              {/* 多系列柱图的排布：分组（各系列并排、颜色区分）还是堆叠（累计口径）。
                  默认分组：堆叠会把几个系列挤进同一根柱，读不出谁是谁。 */}
              {['bar', 'timeseries_bar'].includes(config.chartType || chart.chart_type || 'bar') && (
                <div className="space-y-2">
                  <Label>{t("k_071b744711")}</Label>
                  <Select value={config.seriesLayout === 'stack' ? 'stack' : 'group'}
                    onValueChange={v => updateConfig('seriesLayout', v)}>
                    <SelectTrigger><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="group">{t("k_e41f53e4ea")}</SelectItem>
                      <SelectItem value="stack">{t("k_d7ecd74e90")}</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              )}

              {/* Table value specific settings */}
              {(config.chartType || chart.chart_type) === 'table_value' && (
                <>
                  <Separator />
                  <div className="space-y-4">
                    <h4 className="font-medium">{t("k_298ab87836")}</h4>
                    <div className="space-y-2">
                      <Label>{t("k_0e9360663f")}</Label>
                      <Select
                        value={String(pageSizeOf(config))}
                        onValueChange={v => updateConfig('pageSize', parseInt(v))}
                      >
                        <SelectTrigger>
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          {TABLE_VALUE_PAGE_SIZES.map(n => (
                            <SelectItem key={n} value={String(n)}>{n} 行</SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                      <p className="text-xs text-muted-foreground">
                        分页由服务端按 pageSize / pageNum 取数（每页上限 100 行）：
                        绑定了「支持分页」数据集的明细表恒定按页取，SQL 通道可直接跳页，
                        ES 通道按游标逐页往后翻；统计展示型数据集整页返回。
                      </p>
                      {semantic && (
                        <p className="text-xs text-amber-600">
                          声明式语义图表不支持按页取数（语义层只产 LIMIT n，没有 OFFSET/行总数形状），
                          请改挂数据集。
                        </p>
                      )}
                    </div>
                    <div className="flex items-center gap-2">
                      <Switch
                        checked={config.showIndex !== false}
                        onCheckedChange={v => updateConfig('showIndex', v)}
                      />
                      <Label>{t("k_4c8bcf0684")}</Label>
                    </div>
                    <div className="flex items-center gap-2">
                      <Switch
                        checked={config.striped !== false}
                        onCheckedChange={v => updateConfig('striped', v)}
                      />
                      <Label>{t("k_5fb5c8dcd7")}</Label>
                    </div>
                    <Separator />
                    <div className="flex items-center gap-2">
                      <Switch
                        checked={config.enablePagination !== false}
                        onCheckedChange={v => updateConfig('enablePagination', v)}
                      />
                      <Label>{t("k_1c393c94dc")}</Label>
                    </div>
                    <p className="text-xs text-muted-foreground">
                      只影响不支持分页的数据集（整页返回的统计结果）。明细表走服务端真分页时
                      分页条恒显示 —— 关掉它只会让用户看不到后面还有多少页。
                    </p>
                    <Separator />
                    <div className="space-y-2">
                      <Label>隐藏列（勾选后表格不展示该列）</Label>
                      <div className="flex flex-wrap gap-2">
                        {columnOptions.map(col => {
                          const hidden = hiddenColumnsOf(config).includes(col);
                          return <label key={col} className={`flex items-center gap-1 rounded border px-2 py-1 text-xs ${hidden ? 'bg-muted text-muted-foreground line-through' : ''}`}>
                            <input type="checkbox" className="h-3 w-3 accent-primary" aria-label={`隐藏列 ${col}`} checked={hidden}
                              onChange={() => {
                                const cur = hiddenColumnsOf(config);
                                updateConfig('hiddenColumns', hidden ? cur.filter(c => c !== col) : [...cur, col]);
                              }} />
                            {col}
                          </label>;
                        })}
                      </div>
                    </div>
                    <div className="space-y-2">
                      <Label>取值徽标（单元格值等于指定值时渲染为徽标）</Label>
                      {rawCellBadges.map((raw, idx) => {
                        const rule = { field: '', value: '', label: '', tone: 'blue', ...raw };
                        return (
                        <div key={idx} className="space-y-2 rounded border p-2">
                          <div className="flex items-center gap-2">
                            <Select value={rule.field || undefined} onValueChange={v => patchListItem('cellBadges', rawCellBadges, idx, { field: v })}>
                              <SelectTrigger aria-label={`徽标列 ${idx}`} className="h-8 flex-1 text-xs"><SelectValue placeholder="选择列" /></SelectTrigger>
                              <SelectContent>{colOptionsWith(rule.field).map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}</SelectContent>
                            </Select>
                            <Select value={rule.tone || 'blue'} onValueChange={v => patchListItem('cellBadges', rawCellBadges, idx, { tone: v })}>
                              <SelectTrigger aria-label={`徽标颜色 ${idx}`} className="h-8 w-24 text-xs"><SelectValue /></SelectTrigger>
                              <SelectContent>{TONE_OPTIONS.map(t => <SelectItem key={t.value} value={t.value}>{t.label}</SelectItem>)}</SelectContent>
                            </Select>
                            <Button type="button" size="icon" variant="ghost" aria-label={`删除取值徽标 ${idx}`}
                              onClick={() => updateConfig('cellBadges', rawCellBadges.filter((_, i) => i !== idx))}>
                              <Trash2 className="h-4 w-4" />
                            </Button>
                          </div>
                          <div className="flex items-center gap-2">
                            <Input aria-label={`徽标值 ${idx}`} className="h-8 flex-1 text-xs" placeholder="匹配值，如 critical"
                              value={String(rule.value ?? '')} onChange={e => patchListItem('cellBadges', rawCellBadges, idx, { value: e.target.value })} />
                            <Input aria-label={`徽标文案 ${idx}`} className="h-8 flex-1 text-xs" placeholder="显示文案"
                              value={String(rule.label ?? '')} onChange={e => patchListItem('cellBadges', rawCellBadges, idx, { label: e.target.value })} />
                          </div>
                        </div>
                        );
                      })}
                      <Button type="button" variant="outline" size="sm" className="h-8 text-xs"
                        onClick={() => updateConfig('cellBadges', [...rawCellBadges, { field: columnOptions[0] || '', value: '', label: '标签', tone: 'blue' }])}>
                        <Plus className="mr-1 h-3.5 w-3.5" />添加取值徽标
                      </Button>
                    </div>
                    <div className="space-y-2">
                      <Label>标记列徽标（标记列为真时，在目标列旁附加徽标）</Label>
                      {rawBadgeFlags.map((raw, idx) => {
                        const rule: Record<string, any> = { field: '', label: '', tone: 'blue', targetField: '', ...raw };
                        return (
                        <div key={idx} className="space-y-2 rounded border p-2">
                          <div className="flex items-center gap-2">
                            <Select value={rule.field || undefined} onValueChange={v => patchListItem('badgeFlagColumns', rawBadgeFlags, idx, { field: v })}>
                              <SelectTrigger aria-label={`标记列 ${idx}`} className="h-8 flex-1 text-xs"><SelectValue placeholder="标记列" /></SelectTrigger>
                              <SelectContent>{colOptionsWith(rule.field).map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}</SelectContent>
                            </Select>
                            <Select value={rule.targetField || NONE_COL} onValueChange={v => patchListItem('badgeFlagColumns', rawBadgeFlags, idx, { targetField: v === NONE_COL ? undefined : v })}>
                              <SelectTrigger aria-label={`标记目标列 ${idx}`} className="h-8 flex-1 text-xs"><SelectValue placeholder="附加到目标列" /></SelectTrigger>
                              <SelectContent>
                                <SelectItem value={NONE_COL}>自身列</SelectItem>
                                {colOptionsWith(rule.targetField).map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                              </SelectContent>
                            </Select>
                            <Button type="button" size="icon" variant="ghost" aria-label={`删除标记徽标 ${idx}`}
                              onClick={() => updateConfig('badgeFlagColumns', rawBadgeFlags.filter((_, i) => i !== idx))}>
                              <Trash2 className="h-4 w-4" />
                            </Button>
                          </div>
                          <div className="flex items-center gap-2">
                            <Input aria-label={`标记文案 ${idx}`} className="h-8 flex-1 text-xs" placeholder="徽标文案，如 New"
                              value={String(rule.label ?? '')} onChange={e => patchListItem('badgeFlagColumns', rawBadgeFlags, idx, { label: e.target.value })} />
                            <Select value={rule.tone || 'blue'} onValueChange={v => patchListItem('badgeFlagColumns', rawBadgeFlags, idx, { tone: v })}>
                              <SelectTrigger aria-label={`标记颜色 ${idx}`} className="h-8 w-24 text-xs"><SelectValue /></SelectTrigger>
                              <SelectContent>{TONE_OPTIONS.map(t => <SelectItem key={t.value} value={t.value}>{t.label}</SelectItem>)}</SelectContent>
                            </Select>
                          </div>
                        </div>
                        );
                      })}
                      <Button type="button" variant="outline" size="sm" className="h-8 text-xs"
                        onClick={() => updateConfig('badgeFlagColumns', [...rawBadgeFlags, { field: columnOptions[0] || '', label: 'New', tone: 'blue' }])}>
                        <Plus className="mr-1 h-3.5 w-3.5" />添加标记徽标
                      </Button>
                    </div>
                    <div className="space-y-2">
                      <Label>行过滤规则（前端对已返回行过滤；跨页子集请建带条件的数据集）</Label>
                      {rawRowFilters.map((raw, idx) => {
                        const rule = { field: '', op: 'eq', value: '', ...raw };
                        return (
                        <div key={idx} className="flex items-center gap-2">
                          <Select value={rule.field || undefined} onValueChange={v => patchListItem('filters', rawRowFilters, idx, { field: v })}>
                            <SelectTrigger aria-label={`过滤列 ${idx}`} className="h-8 flex-1 text-xs"><SelectValue placeholder="过滤列" /></SelectTrigger>
                            <SelectContent>{colOptionsWith(rule.field).map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}</SelectContent>
                          </Select>
                          <Select value={rule.op === 'neq' ? 'neq' : 'eq'} onValueChange={v => patchListItem('filters', rawRowFilters, idx, { op: v })}>
                            <SelectTrigger aria-label={`过滤条件 ${idx}`} className="h-8 w-20 text-xs"><SelectValue /></SelectTrigger>
                            <SelectContent>
                              <SelectItem value="eq">等于</SelectItem>
                              <SelectItem value="neq">不等于</SelectItem>
                            </SelectContent>
                          </Select>
                          <Input aria-label={`过滤值 ${idx}`} className="h-8 w-28 text-xs" value={String(rule.value ?? '')}
                            onChange={e => patchListItem('filters', rawRowFilters, idx, { value: e.target.value })} />
                          <Button type="button" size="icon" variant="ghost" aria-label={`删除行过滤 ${idx}`}
                            onClick={() => updateConfig('filters', rawRowFilters.filter((_, i) => i !== idx))}>
                            <Trash2 className="h-4 w-4" />
                          </Button>
                        </div>
                        );
                      })}
                      <Button type="button" variant="outline" size="sm" className="h-8 text-xs"
                        onClick={() => updateConfig('filters', [...rawRowFilters, { field: columnOptions[0] || '', op: 'eq', value: '1' }])}>
                        <Plus className="mr-1 h-3.5 w-3.5" />添加行过滤
                      </Button>
                    </div>
                  </div>
                </>
              )}

              {/* Drill-through link config for table_value */}
              {(config.chartType || chart.chart_type) === 'table_value' && (
                <>
                  <Separator />
                  <div className="space-y-4">
                    <h4 className="font-medium flex items-center gap-2">
                      <Link className="h-4 w-4" />
                      钻透链接
                    </h4>
                    <p className="text-xs text-muted-foreground">
                      配置表格列的钻透链接，点击单元格可跳转到目标页面
                    </p>

                    {(config.links || []).map((link: any, idx: number) => (
                      <div key={idx} className="border rounded-lg p-3 space-y-3">
                        <div className="flex items-center justify-between">
                          <Badge variant="outline">链接 {idx + 1}</Badge>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => {
                              const newLinks = [...(config.links || [])];
                              newLinks.splice(idx, 1);
                              updateConfig('links', newLinks);
                            }}
                          >
                            <Trash2 className="h-4 w-4" />
                          </Button>
                        </div>

                        <div className="grid grid-cols-2 gap-3">
                          <div className="space-y-1">
                            <Label className="text-xs">{t("k_0c3e2b0642")}</Label>
                            <Select
                              value={link.column || ''}
                              onValueChange={v => {
                                const newLinks = [...(config.links || [])];
                                newLinks[idx] = { ...newLinks[idx], column: v };
                                updateConfig('links', newLinks);
                              }}
                            >
                              <SelectTrigger><SelectValue placeholder={t("k_a2af586862")} /></SelectTrigger>
                              <SelectContent>
                                {columnOptions.map((col: string) => (
                                  <SelectItem key={col} value={col}>{col}</SelectItem>
                                ))}
                              </SelectContent>
                            </Select>
                          </div>

                          <div className="space-y-1">
                            <Label className="text-xs">{t("k_66b732c0ef")}</Label>
                            <Select
                              value={String(link.target_page_id || '')}
                              onValueChange={v => {
                                const newLinks = [...(config.links || [])];
                                newLinks[idx] = { ...newLinks[idx], target_page_id: Number(v) };
                                updateConfig('links', newLinks);
                              }}
                            >
                              <SelectTrigger><SelectValue placeholder={t("k_246b83cd0d")} /></SelectTrigger>
                              <SelectContent>
                                {dashboardsList.map((d: any) => (
                                  <SelectItem key={d.id} value={String(d.id)}>{d.name}</SelectItem>
                                ))}
                              </SelectContent>
                            </Select>
                          </div>
                        </div>

                        <div className="space-y-1">
                          <Label className="text-xs">{t("k_b3c3dc49cf")}</Label>
                          <Select
                            value={link.open_mode || 'modal'}
                            onValueChange={v => {
                              const newLinks = [...(config.links || [])];
                              newLinks[idx] = { ...newLinks[idx], open_mode: v };
                              updateConfig('links', newLinks);
                            }}
                          >
                            <SelectTrigger><SelectValue /></SelectTrigger>
                            <SelectContent>
                              <SelectItem value="modal">{t("k_2d1c465a47")}</SelectItem>
                              <SelectItem value="new_page">{t("k_2c0e7c71e5")}</SelectItem>
                              <SelectItem value="same_page">{t("k_994057f8e1")}</SelectItem>
                            </SelectContent>
                          </Select>
                        </div>

                        <div className="space-y-1">
                          <Label className="text-xs">{t("k_27c80de0b1")}</Label>
                          <p className="text-[10px] text-muted-foreground">格式：目标参数名=源列名，每行一个</p>
                          <Textarea
                            className="h-16 text-xs font-mono"
                            placeholder={"region=region\ndate=dt"}
                            value={Object.entries(link.param_mapping || {}).map(([k, v]) => `${k}=${v}`).join('\n')}
                            onChange={e => {
                              const mapping: Record<string, string> = {};
                              e.target.value.split('\n').forEach(line => {
                                const [k, v] = line.split('=').map(s => s.trim());
                                if (k && v) mapping[k] = v;
                              });
                              const newLinks = [...(config.links || [])];
                              newLinks[idx] = { ...newLinks[idx], param_mapping: mapping };
                              updateConfig('links', newLinks);
                            }}
                          />
                        </div>
                      </div>
                    ))}

                    <Button
                      variant="outline"
                      size="sm"
                      className="w-full"
                      onClick={() => {
                        const newLinks = [...(config.links || []), {
                          column: '',
                          target_page_id: 0,
                          open_mode: 'modal',
                          param_mapping: {},
                        }];
                        updateConfig('links', newLinks);
                      }}
                    >
                      <Plus className="h-4 w-4 mr-1" />
                      添加钻透链接
                    </Button>
                  </div>
                </>
              )}

              {/* Text display specific settings */}
              {(config.chartType || chart.chart_type) === 'text_display' && (
                <>
                  <Separator />
                  <div className="space-y-4">
                    <h4 className="font-medium">{t("k_32d1a20960")}</h4>
                    <div className="space-y-2">
                      <Label>{t("k_6316757fb0")}</Label>
                      <Select value={config.valueFormat || 'number'} onValueChange={v => updateConfig('valueFormat', v)}>
                        <SelectTrigger>
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="number">数字 (1,234)</SelectItem>
                          <SelectItem value="percent">百分比 (12.3%)</SelectItem>
                          <SelectItem value="currency">货币 (¥1,234)</SelectItem>
                          <SelectItem value="raw">{t("k_17f8695a7e")}</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                    <div className="space-y-2">
                      <Label>{t("k_969de5da02")}</Label>
                      <Input
                        placeholder="如 ¥、#、总量："
                        value={config.valuePrefix || ''}
                        onChange={e => updateConfig('valuePrefix', e.target.value)}
                      />
                    </div>
                    <div className="space-y-2">
                      <Label>{t("k_c48993524e")}</Label>
                      <Input
                        placeholder={t("k_8ec722b973")}
                        value={config.valueSuffix || ''}
                        onChange={e => updateConfig('valueSuffix', e.target.value)}
                      />
                    </div>
                    <div className="flex items-center gap-2">
                      <Switch
                        checked={config.showComparison !== false}
                        onCheckedChange={v => updateConfig('showComparison', v)}
                      />
                      <Label>{t("k_03ad550dfa")}</Label>
                    </div>
                    <div className="space-y-2">
                      <Label>{t("k_244a08afd5")}</Label>
                      <Input
                        placeholder={t("k_787f50e0fc")}
                        value={config.yoyColumn || ''}
                        onChange={e => updateConfig('yoyColumn', e.target.value)}
                      />
                      <p className="text-xs text-muted-foreground">
                        💡 同比：与去年同期对比（YoY），需在 SQL 中查询去年数据作为单独列
                      </p>
                    </div>
                    <div className="space-y-2">
                      <Label>{t("k_f18a0a153e")}</Label>
                      <Input
                        placeholder={t("k_08ae9be93e")}
                        value={config.momColumn || ''}
                        onChange={e => updateConfig('momColumn', e.target.value)}
                      />
                      <p className="text-xs text-muted-foreground">
                        💡 环比：与上一周期对比（MoM），需在 SQL 中查询上期数据作为单独列
                      </p>
                    </div>
                    <div className="space-y-2">
                      <Label>数值字号: {config.valueFontSize || 48}px</Label>
                      <Slider
                        min={24}
                        max={96}
                        value={[config.valueFontSize || 48]}
                        onValueChange={([v]) => updateConfig('valueFontSize', v)}
                      />
                    </div>
                  </div>
                </>
              )}

              {/* 趋势大数字（big_number_trend）设置：环比开关 */}
              {(config.chartType || chart.chart_type) === 'big_number_trend' && (
                <>
                  <Separator />
                  <div className="space-y-4">
                    <h4 className="font-medium">{t("k_13543aab4d")}</h4>
                    <div className="flex items-center gap-2">
                      <Switch
                        checked={config.showComparison !== false}
                        onCheckedChange={v => updateConfig('showComparison', v)}
                      />
                      <Label>{t("k_93b61be385")}</Label>
                    </div>
                    <p className="text-xs text-muted-foreground">
                      💡 环比取最近两个完整周期；当期未过完时自动跳过并在涨幅处标注
                    </p>
                  </div>
                </>
              )}

              {(effectiveType === 'big_number_trend' || effectiveType === 'text_display') && (() => {
                const kpi = kpiConfigOf(config);
                return <>
                  <Separator />
                  <div className="space-y-3">
                    <div className="flex items-center gap-2">
                      <Switch aria-label="开启 KPI 主副行卡片" checked={!!kpi}
                        onCheckedChange={v => updateConfig('kpi', v
                          ? { valueField: config.yCol || undefined, deltaLabel: 'vs previous period' }
                          : undefined)} />
                      <Label className="font-medium">KPI 卡片展示（主值 + 环比/副行说明）</Label>
                    </div>
                    {kpi && <div className="space-y-3 rounded border p-3">
                      <div className="grid grid-cols-2 gap-3">
                        <div className="space-y-1">
                          <Label className="text-xs">主值列</Label>
                          <Select value={kpi.valueField || AUTO_COL} onValueChange={v => updateKpi('valueField', v === AUTO_COL ? undefined : v)}>
                            <SelectTrigger aria-label="KPI主值列" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                            <SelectContent>
                              <SelectItem value={AUTO_COL}>自动（数值映射列）</SelectItem>
                              {columnOptions.map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                            </SelectContent>
                          </Select>
                        </div>
                        <div className="space-y-1">
                          <Label className="text-xs">主值单位后缀</Label>
                          <Input aria-label="KPI单位" className="h-8 text-xs" placeholder="如 %、台、例" value={kpi.unit || ''}
                            onChange={e => updateKpi('unit', e.target.value)} />
                        </div>
                        <div className="space-y-1">
                          <Label className="text-xs">环比列（值为百分数，自动带正负号与 %）</Label>
                          <Select value={kpi.deltaField || NONE_COL} onValueChange={v => updateKpi('deltaField', v === NONE_COL ? undefined : v)}>
                            <SelectTrigger aria-label="KPI环比列" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                            <SelectContent>
                              <SelectItem value={NONE_COL}>不显示环比</SelectItem>
                              {columnOptions.map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                            </SelectContent>
                          </Select>
                        </div>
                        <div className="space-y-1">
                          <Label className="text-xs">环比说明文字</Label>
                          <Input aria-label="KPI环比说明" className="h-8 text-xs" placeholder="如 vs previous period / 较上期"
                            value={kpi.deltaLabel ?? ''} onChange={e => updateKpi('deltaLabel', e.target.value || undefined)} />
                        </div>
                        <div className="space-y-1">
                          <Label className="text-xs">副行引用列（模板里 {'{value}'} 取它）</Label>
                          <Select value={kpi.captionField || NONE_COL} onValueChange={v => updateKpi('captionField', v === NONE_COL ? undefined : v)}>
                            <SelectTrigger aria-label="KPI副行列" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                            <SelectContent>
                              <SelectItem value={NONE_COL}>不引用列</SelectItem>
                              {columnOptions.map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                            </SelectContent>
                          </Select>
                        </div>
                        <div className="space-y-1">
                          <Label className="text-xs">副行模板（支持 {'{value}'} 与 {'{列名}'}）</Label>
                          <Input aria-label="KPI副行模板" className="h-8 text-xs" placeholder="如：完成率 {value}%"
                            value={kpi.captionTemplate || ''} onChange={e => updateKpi('captionTemplate', e.target.value)} />
                        </div>
                      </div>
                      <div className="space-y-1">
                        <Label className="text-xs">静态副行文案（未填模板时生效）</Label>
                        <Input aria-label="KPI静态副行" className="h-8 text-xs" placeholder="如：期内活跃设备均次"
                          value={kpi.caption || ''} onChange={e => updateKpi('caption', e.target.value)} />
                      </div>
                    </div>}
                  </div>
                </>;
              })()}

              <Separator />

              <div className="space-y-4">
                <h4 className="font-medium">{t("k_d01968d876")}</h4>

                <div className="flex items-center gap-2">
                  <Switch
                    checked={config.enableTimeAgg || false}
                    onCheckedChange={v => updateConfig('enableTimeAgg', v)}
                  />
                  <Label>{t("k_612dc6af99")}</Label>
                </div>

                <div className="grid grid-cols-2 gap-4">
                  <div className="space-y-2">
                    <Label>{t("k_924f63b2f6")}</Label>
                    <Select
                      value={config.timeGranularity || 'auto'}
                      onValueChange={v => updateConfig('timeGranularity', v)}
                    >
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="auto">{t("k_00ab1b8858")}</SelectItem>
                        <SelectItem value="hour">{t("k_3ae9822387")}</SelectItem>
                        <SelectItem value="day">{t("k_6a0d40d657")}</SelectItem>
                        <SelectItem value="week">{t("k_6ccceba5c4")}</SelectItem>
                        <SelectItem value="month">{t("k_7bae1e0954")}</SelectItem>
                        <SelectItem value="year">{t("k_a55dd3bc11")}</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="space-y-2">
                    <Label>{t("k_fa3207b98d")}</Label>
                    <Select
                      value={config.aggMethod || 'sum'}
                      onValueChange={v => updateConfig('aggMethod', v)}
                    >
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="sum">{t("k_1609bae691")}</SelectItem>
                        <SelectItem value="avg">{t("k_0d47be0685")}</SelectItem>
                        <SelectItem value="max">{t("k_01821997b7")}</SelectItem>
                        <SelectItem value="min">{t("k_c3d641f190")}</SelectItem>
                        <SelectItem value="count">{t("k_37802b1dfc")}</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                </div>

                <p className="text-xs text-muted-foreground">
                  💡 时间聚合会自动按指定粒度对数据进行分组汇总。例如选择"按天"，则同一小时的数据会合并为一条。
                </p>
              </div>
            </TabsContent>

            <TabsContent value="style" className="space-y-4 mt-4">
              <div className="space-y-2">
                <Label>{t("k_aa036b50bf")}</Label>
                <div className="flex flex-wrap gap-2">
                  {CHART_COLORS.map((color, index) => (
                    <div
                      key={index}
                      className={`w-8 h-8 rounded cursor-pointer border-2 ${
                        config.colorScheme?.includes(color) ? 'border-primary' : 'border-transparent'
                      }`}
                      style={{ background: color }}
                      onClick={() => {
                        const currentColors = config.colorScheme || [];
                        const newColors = currentColors.includes(color)
                          ? currentColors.filter((c: string) => c !== color)
                          : [...currentColors, color];
                        updateConfig('colorScheme', newColors);
                      }}
                    />
                  ))}
                </div>
              </div>

              <div className="space-y-2">
                <Label>边框圆角: {config.borderRadius || 10}px</Label>
                <Slider
                  min={0}
                  max={20}
                  value={[config.borderRadius || 10]}
                  onValueChange={([v]) => updateConfig('borderRadius', v)}
                />
              </div>

              <div className="space-y-2">
                <Label>内边距: {config.padding || 8}px</Label>
                <Slider
                  min={0}
                  max={32}
                  value={[config.padding || 8]}
                  onValueChange={([v]) => updateConfig('padding', v)}
                />
              </div>
            </TabsContent>

            <TabsContent value="axis" className="space-y-4 mt-4">
              <div className="flex items-center gap-2">
                <Switch
                  checked={config.showXAxis !== false}
                  onCheckedChange={v => updateConfig('showXAxis', v)}
                />
                <Label>{t("k_0a431d2d54")}</Label>
              </div>

              <div className="space-y-2">
                <Label>
                  X轴标签旋转角度: {config.xAxisLabelRotate ? `${config.xAxisLabelRotate}°` : '自动'}
                </Label>
                <Slider
                  min={0}
                  max={90}
                  value={[config.xAxisLabelRotate || 0]}
                  onValueChange={([v]) => updateConfig('xAxisLabelRotate', v)}
                />
                {/* 0 = 自动：类目多/标签长时由图表引擎选角度并撑高轴带，避免 x 轴文字挤成一坨 */}
                <p className="text-[10px] text-muted-foreground">0° 为自动（数据多、名称长时自动倾斜并留足轴下空间）</p>
              </div>

              <div className="flex items-center gap-2">
                <Switch
                  checked={config.showYAxis !== false}
                  onCheckedChange={v => updateConfig('showYAxis', v)}
                />
                <Label>{t("k_d07a390700")}</Label>
              </div>

              <div className="space-y-2">
                <Label>{t("k_deac0a9bb8")}</Label>
                <Input
                  placeholder={t("k_deac0a9bb8")}
                  value={config.yAxisName || ''}
                  onChange={e => updateConfig('yAxisName', e.target.value)}
                />
              </div>

              <div className="flex items-center gap-2">
                <Switch
                  checked={config.showGrid !== false}
                  onCheckedChange={v => updateConfig('showGrid', v)}
                />
                <Label>{t("k_a887b6163f")}</Label>
              </div>
            </TabsContent>

            {!semantic && <TabsContent value="datasource" className="space-y-4 mt-4">
              {/* 取数口径唯一入口：从角色授权内的数据集清单选一个（本面板不录入也不执行 SQL） */}
              <div className="space-y-2">
                <Label className="flex items-center gap-2">
                  <Database className="h-4 w-4" />
                  数据集
                </Label>
                {/* 可搜索选择（ui-resource-display §2）：清单 20+ 条时下拉盲选不可用，
                    关键词同时命名称/描述/字段业务名/数据源名（keywords 不展示只参与匹配） */}
                <SearchSelect
                  ariaLabel="数据集"
                  value={String(datasetId || '')}
                  onValueChange={(v: string) => { setDatasetId(Number(v)); updateConfig('datasource', undefined); }}
                  options={datasets.map((ds: any) => ({
                    value: String(ds.id),
                    label: ds.name,
                    description: [
                      ds.datasource_name || '默认引擎',
                      DATASET_KIND_LABELS[String(ds.source_type || 'sql').toLowerCase()] || ds.source_type,
                      ds.field_count ? `${ds.field_count} 字段` : '',
                    ].filter(Boolean).join(' · '),
                    keywords: datasetSearchText(ds),
                  }))}
                  placeholder={datasetsLoading ? '正在加载数据集清单…' : '搜索并选择数据集'}
                  searchPlaceholder="按名称/描述/字段/数据源过滤…"
                  emptyText="当前角色清单内没有可选数据集"
                  loading={datasetsLoading}
                  error={datasetsError}
                  onRetry={loadDatasets}
                  disabled={datasetsLoading}
                />
                {datasetsError && (
                  <div className="flex items-center gap-2 text-xs text-destructive">
                    <AlertTriangle className="h-3.5 w-3.5 flex-shrink-0" />
                    <span className="flex-1">{datasetsError}</span>
                    <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={loadDatasets}>{t("k_e2d53a6d3a")}</Button>
                  </div>
                )}
                {!datasetsLoading && !datasetsError && datasets.length === 0 && (
                  <p className="text-xs text-muted-foreground">
                    当前角色没有可挂的数据集。可挂清单 =「角色权限 → 数据集」已授权
                    <span className="whitespace-nowrap"> ∧ </span>「角色权限 → 数据源」至少能执行该数据集的一个源：
                    两层任一为空都会回到这里（请先到「数据集」页定义口径，再找管理员补授权）。
                  </p>
                )}
                <p className="text-xs text-muted-foreground">
                  💡 口径在「数据集」页定义（字段声明 / 认证 / 血缘 / 角色清单都在那一层），
                  看板只做可视化装配；数据集改了口径图表即生效（不复制 SQL，单口径）。
                </p>

                {/* 执行数据源切换（看板级选源）：仅当该数据集对当前身份可在 >1 个源上执行时提供。
                    选项一律业务名（内部 id 属黑盒 §7）；存进 config.datasource，保存后随刷新下递服务端。 */}
                {sourceScope.length > 1 && (
                  <div className="space-y-1.5 rounded-md border bg-muted/20 p-2">
                    <Label className="flex items-center gap-1.5 text-xs">
                      <Database className="h-3.5 w-3.5" />执行数据源
                    </Label>
                    <Select value={pinnedSource || '__auto__'}
                      onValueChange={v => updateConfig('datasource', v === '__auto__' ? undefined : v)}>
                      <SelectTrigger className="h-8 text-xs"><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value="__auto__">{t("k_cacd6fa0e0")}</SelectItem>
                        {sourceScope.map(n => <SelectItem key={n} value={n}>{n}</SelectItem>)}
                      </SelectContent>
                    </Select>
                    <p className="text-[11px] text-muted-foreground">
                      该数据集可在 {sourceScope.length} 个已授权数据源上执行；此处为当前图表钉选执行源（存业务名，
                      跨查看者按其角色权限裁决）。不选则按数据集默认口径自动定源。
                    </p>
                  </div>
                )}

                {/* 查看数据：只预览已授权数据集的样本行（服务端编译与治理），不录入也不执行任何 SQL */}
                <div className="space-y-2 pt-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <Button size="sm" variant="outline" className="h-7 text-xs"
                      onClick={runPreview}
                      disabled={!datasetId || previewLoading || datasetsLoading || !!datasetsError}>
                      <Play className="h-3 w-3 mr-1" />
                      {previewLoading ? '取数中…' : '预览数据'}
                    </Button>
                    <span className="text-[11px] text-muted-foreground">
                      按数据集口径取前 {PREVIEW_ROWS} 行（未套用看板当前参数与筛选）
                    </span>
                  </div>
                  {previewError && (
                    <div role="alert" className="flex items-center gap-2 text-xs text-destructive">
                      <AlertTriangle className="h-3.5 w-3.5 flex-shrink-0" />
                      <span className="flex-1">{previewError}</span>
                      <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={runPreview}
                        disabled={previewLoading}>{t("k_e2d53a6d3a")}</Button>
                    </div>
                  )}
                  {preview && (preview.columns.length === 0
                    ? <p className="text-xs text-muted-foreground">{t("k_8add2abbfc")}</p>
                    : (
                      <div className="max-h-52 overflow-auto rounded-md border">
                        <table className="w-full text-[11px]">
                          <thead className="sticky top-0 bg-muted">
                            <tr>{preview.columns.map(c => (
                              <th key={c} className="px-2 py-1 text-left font-medium whitespace-nowrap">{c}</th>
                            ))}</tr>
                          </thead>
                          <tbody>
                            {preview.rows.map((r, i) => (
                              <tr key={i} className="border-t">
                                {preview.columns.map(c => (
                                  <td key={c} className="px-2 py-1 whitespace-nowrap">{r?.[c] ?? ''}</td>
                                ))}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    ))}
                  {preview && (
                    <p className="text-[11px] text-muted-foreground">
                      样本 {preview.rows.length} 行 · {preview.columns.length} 列；列名与行数均为当前身份可见口径（敏感列已按治理剔除/脱敏）。
                    </p>
                  )}
                </div>
              </div>

              <Separator />

              {/* Chart info（资源引用一律显示业务名，不裸显内部 id） */}
              <div className="p-4 bg-muted rounded-lg space-y-2">
                <h4 className="font-medium mb-2">{t("k_3ae8d76297")}</h4>
                <div className="grid grid-cols-2 gap-2 text-sm">
                  <div>
                    <span className="text-muted-foreground">{t("k_e4909bc299")}</span>
                    {selectedDataset?.name
                      || (boundDataset ? '不在当前角色清单内（可能已撤权/停用，请重新选择）' : '尚未绑定')}
                  </div>
                  <div><span className="text-muted-foreground">{t("k_72f9128b0a")}</span>
                    {CHART_TYPES.find(t => t.value === (config.chartType || chart.chart_type))?.label || chart.chart_type}
                  </div>
                  <div>
                    <span className="text-muted-foreground">{t("k_f3b396877e")}</span>
                    {pinnedSource
                      || selectedDataset?.datasource_name
                      || (boundDataset ? '按查看者角色定源' : '未绑定')}
                    {pinnedSource && <span className="ml-1 text-[11px] text-muted-foreground">{t("k_413ac44623")}</span>}
                  </div>
                  <div><span className="text-muted-foreground">{t("k_4668a1aee4")}</span>
                    {chart.updated_at ? new Date(chart.updated_at).toLocaleString('zh-CN') : '-'}
                  </div>
                </div>
                {(selectedDataset || (boundDataset && chart?.source_id)) && (
                  <Button variant="link" size="sm" className="h-6 p-0 text-xs flex items-center gap-1"
                    onClick={() => navigate(`/data/datasets/${datasetId || chart.source_id}`)}>
                    <ExternalLink className="h-3.5 w-3.5" />在数据集页查看口径
                  </Button>
                )}
              </div>

              {legacySqlChart && (
                <div className="rounded-lg border border-amber-300 bg-amber-50 dark:bg-amber-950/30 p-3 text-xs flex items-start gap-2">
                  <AlertTriangle className="h-4 w-4 text-amber-600 flex-shrink-0 mt-0.5" />
                  <div className="space-y-1">
                    <p className="font-medium">{t("k_557f92dfd2")}</p>
                    <p>{t("k_84ffb8f8c2")}</p>
                  </div>
                </div>
              )}
            </TabsContent>}
          </Tabs>
          {semantic && <p className="mt-4 text-xs text-muted-foreground">{t("k_5d6762a9ea")}</p>}
        </ScrollArea>

        <DialogFooter>
          <Button variant="outline" disabled={saving} onClick={onClose}>{t("k_4d0b4688c7")}</Button>
          <Button disabled={saving} onClick={handleSave}>{saving ? '保存中…' : '保存'}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
