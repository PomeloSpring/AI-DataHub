import { useState, useCallback, useEffect, useMemo, useId } from 'react';
import { useNavigate } from 'react-router-dom';
import { Database, Link, Plus, Trash2, ExternalLink, AlertTriangle, Play } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { CHART_TYPES } from '../DashboardChart';
import {
  TABLE_VALUE_PAGE_SIZES, hiddenColumnsOf, kpiConfigOf, pageSizeOf, type KpiDisplayConfig,
} from '@/lib/dashboardDesign';
import { isDemoChart } from '@/lib/dashboardDemo';
import { applyFieldFormats } from '@/lib/fieldFormat';
import { DATASET_KIND_LABELS, datasetPreviewPayload, datasetSearchText } from '@/lib/datasetPickerFilter';
import { configTextEn } from '@/lib/i18nValue';
import client from '../../api/client';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { SearchSelect } from '@/components/ui/search-select';
import { Separator } from '@/components/ui/separator';
import { Textarea } from '@/components/ui/textarea';
import { Badge } from '@/components/ui/badge';

/** 侧边栏数据集预览样本上限：只预览前 20 行（治理口径仍走服务端 preview），不是导出 */
const PREVIEW_ROWS = 20;
const NONE_COL = '__none__';
const AUTO_COL = '__auto__';
const TONE_OPTIONS = [
  { value: 'blue', label: '蓝' }, { value: 'green', label: '绿' }, { value: 'amber', label: '琥珀' },
  { value: 'red', label: '红' }, { value: 'purple', label: '紫' }, { value: 'slate', label: '灰' },
];

interface ChartDataConfigBodyProps {
  chart: any;
  /** 切换绑定数据集（原子更新 chart.source_type/source_id 并清空旧缓存触发画布重取） */
  onSourceChange: (chartId: number, datasetId: number) => void;
  onWidgetConfigChange: (chartId: number, key: string | Record<string, any>, value?: any) => void;
  onWidgetI18nChange?: (chartId: number, key: string, enValue: string) => void;
}

/**
 * 非控件图表「数据」页的完整配置主体（承接原「高级配置」弹窗的数据集/字段/表格/KPI/聚合配置）。
 * 所有 config 键与既有消费端同名同义，修改通过 onWidgetConfigChange 实时进编辑器草稿，随「保存」统一落库。
 */
export default function ChartDataConfigBody({
  chart, onSourceChange, onWidgetConfigChange, onWidgetI18nChange,
}: ChartDataConfigBodyProps) {
  const { t } = useTranslation(['ui', 'ui']);
  const navigate = useNavigate();
  const datalistId = useId().replace(/:/g, '');
  // 中文事实源（与 handleWidgetConfigChange 合并底一致），英文界面下避免把英文覆盖写回中文列
  const config: Record<string, any> = (chart?.config_zh && typeof chart.config_zh === 'object')
    ? chart.config_zh : (chart?.config || {});
  const semantic = chart?.query_source === 'semantic' || !!chart?.semantic_query;
  const effectiveType = config.chartType || chart?.chart_type || '';
  const isKpi = !!kpiConfigOf(config);

  const [datasets, setDatasets] = useState<any[]>([]);
  const [datasetsLoading, setDatasetsLoading] = useState(false);
  const [datasetsError, setDatasetsError] = useState('');
  const [datasetId, setDatasetId] = useState<number>(String(chart?.source_type) === 'dataset' ? Number(chart?.source_id || 0) : 0);
  const [preview, setPreview] = useState<{ columns: string[]; rows: any[] } | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState('');
  const [dashboardsList, setDashboardsList] = useState<any[]>([]);

  const loadDatasets = useCallback(() => {
    setDatasetsLoading(true);
    setDatasetsError('');
    client.get('/datasets/').then(({ data }) => {
      setDatasets(Array.isArray(data?.items) ? data.items : []);
    }).catch(() => {
      setDatasets([]);
      setDatasetsError('数据集清单加载失败，请重试；未加载清单时无法改挂数据集。');
    }).finally(() => setDatasetsLoading(false));
  }, []);

  useEffect(() => {
    if (!semantic) loadDatasets();
    client.get('/dashboard/').then(({ data }) => {
      setDashboardsList(Array.isArray(data) ? data : (data?.items || []));
    }).catch(() => { /* 钻透目标看板列表失败不阻塞其它配置，下拉显示空 */ });
    // 仅在切换图表或挂载时拉一次清单；datasets 变化不应反复请求
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [semantic]);

  // 外部 source_id 变化（如组件库拖入/撤销重做）时同步本地 datasetId
  useEffect(() => {
    const next = String(chart?.source_type) === 'dataset' ? Number(chart?.source_id || 0) : 0;
    setDatasetId(prev => (prev !== next ? next : prev));
  }, [chart?.source_id, chart?.source_type]);

  // 换数据集就丢掉上一份样本，避免旧响应冒充新数据集数据
  useEffect(() => { setPreview(null); setPreviewError(''); }, [datasetId]);

  const runPreview = useCallback(async () => {
    if (!datasetId) { setPreviewError('请先选择数据集'); return; }
    setPreviewLoading(true);
    setPreviewError('');
    setPreview(null);
    try {
      const payload: Record<string, any> = datasetPreviewPayload(PREVIEW_ROWS);
      if (config.datasource) payload.datasource = String(config.datasource);
      const { data } = await client.post(`/datasets/${datasetId}/preview`, payload);
      setPreview(applyFieldFormats({
        columns: data.columns || [],
        rows: (data.rows || []).slice(0, PREVIEW_ROWS),
        field_formats: data.field_formats,
      }));
    } catch (e: any) {
      setPreviewError(e?.response?.data?.detail || '预览未完成，请稍后重试或到数据集页核实该数据集是否可取数');
    } finally {
      setPreviewLoading(false);
    }
  }, [datasetId, config.datasource]);

  const selectedDataset = datasets.find(d => Number(d.id) === Number(datasetId)) || null;
  const boundDataset = String(chart?.source_type) === 'dataset' && !!chart?.source_id;
  const sourceScope: string[] = (selectedDataset?.usable_now?.length
    ? selectedDataset.usable_now : selectedDataset?.available_source_names) || [];
  const pinnedSource = String(config.datasource || '');
  const legacySqlChart = !semantic && !!(chart?.sql_query || '').trim()
    && !(chart?.config as any)?.as_bot_design && !isDemoChart({ config });

  const columnOptions = useMemo(() => {
    const cols: string[] = [];
    try {
      const cached = chart?.data_cache ? (typeof chart.data_cache === 'string' ? JSON.parse(chart.data_cache) : chart.data_cache) : null;
      (cached?.columns || []).forEach((c: any) => c && cols.push(String(c)));
    } catch { /* 脏缓存不污染候选清单 */ }
    (preview?.columns || []).forEach((c: string) => c && cols.push(String(c)));
    const decl = selectedDataset?.field_config;
    const fields = typeof decl === 'string' ? (() => { try { return JSON.parse(decl); } catch { return []; } })() : decl;
    (Array.isArray(fields) ? fields : []).forEach((f: any) => {
      const name = f?.label || f?.field;
      if (name) cols.push(String(name));
    });
    return Array.from(new Set(cols));
  }, [chart?.data_cache, selectedDataset, preview]);

  const updateConfig = useCallback((key: string, value: any) => {
    onWidgetConfigChange(chart.id, key, value);
  }, [chart.id, onWidgetConfigChange]);

  const updateKpi = (key: keyof KpiDisplayConfig, value: string | undefined) => {
    const next: Record<string, any> = { ...(config.kpi || {}) };
    if (value === undefined || value === '') delete next[key];
    else next[key] = value;
    updateConfig('kpi', Object.keys(next).length ? next : undefined);
  };
  const patchListItem = (key: string, list: any[], idx: number, patch: Record<string, any>) =>
    updateConfig(key, list.map((item, i) => (i === idx ? { ...item, ...patch } : item)));
  const rawList = (v: unknown): Record<string, any>[] => (Array.isArray(v) ? v : []);
  const colOptionsWith = (extra: unknown): string[] => {
    const name = typeof extra === 'string' ? extra.trim() : '';
    return name && !columnOptions.includes(name) ? [...columnOptions, name] : columnOptions;
  };
  const rawCellBadges = rawList(config.cellBadges);
  const rawBadgeFlags = rawList(config.badgeFlagColumns);
  const rawRowFilters = rawList(config.filters);

  return (
    <div className="space-y-4 text-xs">
      {semantic ? (
        <p className="text-muted-foreground">{t('k_5d6762a9ea') || '语义图表：声明式查询保持不变，不展示生成 SQL。'}</p>
      ) : (
        <div className="space-y-3">
          <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">数据集</div>
          <div className="space-y-2">
            <Label className="flex items-center gap-2 text-xs">
              <Database className="h-3.5 w-3.5" />绑定数据集
            </Label>
            <SearchSelect
              ariaLabel="数据集"
              value={String(datasetId || '')}
              onValueChange={(v: string) => {
                const id = Number(v) || 0;
                setDatasetId(id);
                updateConfig('datasource', undefined);
                onSourceChange(chart.id, id);
              }}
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
              <div role="alert" className="flex items-center gap-2 text-xs text-destructive">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                <span className="flex-1">{datasetsError}</span>
                <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={loadDatasets}>重试</Button>
              </div>
            )}
            {!datasetsLoading && !datasetsError && datasets.length === 0 && (
              <p className="text-[11px] text-muted-foreground">
                当前角色没有可挂的数据集（可挂清单 = 角色授权的数据集 ∩ 至少一个可执行的数据源）。
              </p>
            )}
            <p className="text-[11px] text-muted-foreground">
              口径在「数据集」页定义，看板只做可视化装配；改挂后立即作用于本图草稿，保存后生效。
            </p>

            {sourceScope.length > 1 && (
              <div className="space-y-1.5 rounded-md border bg-muted/20 p-2">
                <Label className="flex items-center gap-1.5 text-xs">
                  <Database className="h-3.5 w-3.5" />执行数据源
                </Label>
                <Select value={pinnedSource || AUTO_COL}
                  onValueChange={v => updateConfig('datasource', v === AUTO_COL ? undefined : v)}>
                  <SelectTrigger aria-label="执行数据源" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value={AUTO_COL}>自动（按数据集默认定源）</SelectItem>
                    {sourceScope.map(n => <SelectItem key={n} value={n}>{n}</SelectItem>)}
                  </SelectContent>
                </Select>
                <p className="text-[11px] text-muted-foreground">
                  该数据集可在 {sourceScope.length} 个已授权数据源上执行；选项为业务名，按查看者角色权限裁决。
                </p>
              </div>
            )}

            <div className="space-y-2 pt-1">
              <div className="flex items-center gap-2 flex-wrap">
                <Button size="sm" variant="outline" className="h-7 text-xs"
                  onClick={runPreview}
                  disabled={!datasetId || previewLoading || datasetsLoading || !!datasetsError}>
                  <Play className="h-3 w-3 mr-1" />
                  {previewLoading ? '取数中…' : '预览数据'}
                </Button>
                <span className="text-[11px] text-muted-foreground">按数据集口径取前 {PREVIEW_ROWS} 行</span>
              </div>
              {previewError && (
                <div role="alert" className="flex items-center gap-2 text-xs text-destructive">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  <span className="flex-1">{previewError}</span>
                  <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={runPreview}
                    disabled={previewLoading}>重试</Button>
                </div>
              )}
              {preview && (preview.columns.length === 0
                ? <p className="text-xs text-muted-foreground">预览未返回数据行</p>
                : (
                  <div className="max-h-48 overflow-auto rounded-md border">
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
                  样本 {preview.rows.length} 行 · {preview.columns.length} 列（已按治理规则脱敏/剔除敏感列）
                </p>
              )}
            </div>

            <div className="rounded-md bg-muted/60 p-2.5 space-y-1 text-[11px]">
              <div>数据集：{selectedDataset?.name
                || (boundDataset ? '不在当前角色清单内（可能已撤权/停用）' : '尚未绑定')}</div>
              <div>执行源：{pinnedSource || selectedDataset?.datasource_name || (boundDataset ? '按查看者角色定源' : '未绑定')}
                {pinnedSource && <span className="ml-1 text-muted-foreground">（已钉选）</span>}</div>
              {(selectedDataset || boundDataset) && (
                <Button variant="link" size="sm" className="h-6 p-0 text-xs" onClick={() => navigate(`/data/datasets/${datasetId || chart.source_id}`)}>
                  <ExternalLink className="h-3.5 w-3.5 mr-1" />在数据集页查看口径
                </Button>
              )}
            </div>
            {legacySqlChart && (
              <div className="rounded-md border border-amber-300 bg-amber-50 dark:bg-amber-950/30 p-2.5 text-[11px] flex items-start gap-2">
                <AlertTriangle className="h-3.5 w-3.5 text-amber-600 shrink-0 mt-0.5" />
                <p>该图表仍含旧版手写 SQL 残留；当前取数只认绑定数据集，重新选择数据集后可彻底清理。</p>
              </div>
            )}
          </div>
        </div>
      )}

      <Separator />

      {/* 标题与说明（副标题文案） */}
      <div className="space-y-2">
        <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">标题与说明</div>
        <div className="space-y-1">
          <Label className="text-xs">卡片副标题 / 说明（note）</Label>
          <Input className="h-8 text-xs" aria-label="卡片说明" value={config.description || ''}
            placeholder="如：按周统计 · 不含未完结周期" onChange={e => updateConfig('description', e.target.value)} />
        </div>
        <div className="grid grid-cols-2 gap-2">
          <div className="space-y-1">
            <Label className="text-[11px] font-normal">英文图内标题</Label>
            <Input className="h-7 text-xs" aria-label="英文图内标题" value={configTextEn(chart, 'title')}
              placeholder="可选" onChange={e => onWidgetI18nChange?.(chart.id, 'title', e.target.value)} />
          </div>
          <div className="space-y-1">
            <Label className="text-[11px] font-normal">英文副标题</Label>
            <Input className="h-7 text-xs" aria-label="英文卡片说明" value={configTextEn(chart, 'description')}
              placeholder="可选" onChange={e => onWidgetI18nChange?.(chart.id, 'description', e.target.value)} />
          </div>
        </div>
      </div>

      <Separator />

      {/* 字段映射与 KPI 配置 */}
      <div className="space-y-3">
        <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">字段映射</div>
        <datalist id={datalistId}>
          {columnOptions.map(c => <option key={c} value={c} />)}
        </datalist>
        {!isKpi && (
          <div className="grid grid-cols-2 gap-2">
            <div className="space-y-1">
              <Label className="text-xs">X 轴 / 维度列</Label>
              <Input list={datalistId} aria-label="X轴维度列" className="h-8 text-xs" placeholder={t('k_9741bc8c5f')}
                value={config.xCol || ''} onChange={e => updateConfig('xCol', e.target.value)} />
            </div>
            <div className="space-y-1">
              <Label className="text-xs">Y 轴 / 数值列</Label>
              <Input list={datalistId} aria-label="Y轴数值列" className="h-8 text-xs" placeholder={t('k_9741bc8c5f')}
                value={config.yCol || ''} onChange={e => updateConfig('yCol', e.target.value)} />
            </div>
            <div className="col-span-2 space-y-1">
              <Label className="text-xs">分组 / 系列列</Label>
              <Input list={datalistId} aria-label="分组系列列" className="h-8 text-xs" placeholder="多系列时填写分组列"
                value={config.groupCol || ''} onChange={e => updateConfig('groupCol', e.target.value)} />
            </div>
          </div>
        )}
        {columnOptions.length > 0 && (
          <p className="text-[10px] text-muted-foreground">候选列：{columnOptions.slice(0, 8).join('、')}{columnOptions.length > 8 ? ` 等 ${columnOptions.length} 列` : ''}</p>
        )}

        {['bar', 'timeseries_bar'].includes(effectiveType) && (
          <div className="space-y-1">
            <Label className="text-xs">多系列排布</Label>
            <Select value={config.seriesLayout === 'stack' ? 'stack' : 'group'} onValueChange={v => updateConfig('seriesLayout', v)}>
              <SelectTrigger aria-label="多系列排布" className="h-8 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="group">分组（并排显示）</SelectItem>
                <SelectItem value="stack">堆叠（累计显示）</SelectItem>
              </SelectContent>
            </Select>
          </div>
        )}

        {(effectiveType === 'big_number_trend' || effectiveType === 'text_display') && (
          <div className="space-y-3 rounded-md border p-3">
            {!isKpi && effectiveType === 'big_number_trend' && (
              <div className="flex items-center gap-2">
                <Switch aria-label="趋势大数字环比开关" checked={config.showComparison !== false}
                  onCheckedChange={v => updateConfig('showComparison', v)} />
                <Label className="text-xs">自动显示环比（取最近两个完整周期）</Label>
              </div>
            )}
            <div className="flex items-center gap-2">
              <Switch aria-label="开启 KPI 主副行卡片" checked={isKpi}
                onCheckedChange={v => updateConfig('kpi', v
                  ? { valueField: config.yCol || undefined, deltaLabel: 'vs previous period' }
                  : undefined)} />
              <Label className="text-xs font-medium">KPI 卡片展示（主值 + 环比/副行说明）</Label>
            </div>
            {isKpi && (
              <p className="text-[11px] text-muted-foreground">开启后可在「外观」页配置文字位置、字号与标签/副行配色。</p>
            )}
            {isKpi && <div className="space-y-2 pt-1">
              <div className="grid grid-cols-2 gap-2">
                <div className="space-y-1">
                  <Label className="text-xs">主值列</Label>
                  <Select value={config.kpi.valueField || AUTO_COL} onValueChange={v => updateKpi('valueField', v === AUTO_COL ? undefined : v)}>
                    <SelectTrigger aria-label="KPI主值列" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value={AUTO_COL}>自动（数值映射列）</SelectItem>
                      {columnOptions.map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">主值单位后缀</Label>
                  <Input aria-label="KPI单位" className="h-8 text-xs" placeholder="如 %、台、例" value={config.kpi.unit || ''}
                    onChange={e => updateKpi('unit', e.target.value)} />
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">环比列（百分数）</Label>
                  <Select value={config.kpi.deltaField || NONE_COL} onValueChange={v => updateKpi('deltaField', v === NONE_COL ? undefined : v)}>
                    <SelectTrigger aria-label="KPI环比列" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NONE_COL}>不显示环比</SelectItem>
                      {columnOptions.map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">环比说明文字</Label>
                  <Input aria-label="KPI环比说明" className="h-8 text-xs" placeholder="如 vs previous period"
                    value={config.kpi.deltaLabel ?? ''} onChange={e => updateKpi('deltaLabel', e.target.value || undefined)} />
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">副行引用列</Label>
                  <Select value={config.kpi.captionField || NONE_COL} onValueChange={v => updateKpi('captionField', v === NONE_COL ? undefined : v)}>
                    <SelectTrigger aria-label="KPI副行列" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NONE_COL}>不引用列</SelectItem>
                      {columnOptions.map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">副行模板</Label>
                  <Input aria-label="KPI副行模板" className="h-8 text-xs" placeholder="支持 {value} 与 {列名}"
                    value={config.kpi.captionTemplate || ''} onChange={e => updateKpi('captionTemplate', e.target.value)} />
                </div>
              </div>
              <div className="space-y-1">
                <Label className="text-xs">静态副行文案（未填模板时生效）</Label>
                <Input aria-label="KPI静态副行" className="h-8 text-xs" placeholder="如：期内活跃设备均次"
                  value={config.kpi.caption || ''} onChange={e => updateKpi('caption', e.target.value)} />
              </div>
            </div>}
          </div>
        )}

        {effectiveType === 'text_display' && (
          <div className="space-y-2 rounded-md border p-3">
            <Label className="text-xs font-medium">文本大数字格式</Label>
            <Select value={config.valueFormat || 'number'} onValueChange={v => updateConfig('valueFormat', v)}>
              <SelectTrigger aria-label="数值格式" className="h-8 text-xs"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="number">数字 (1,234)</SelectItem>
                <SelectItem value="percent">百分比 (12.3%)</SelectItem>
                <SelectItem value="currency">货币 (¥1,234)</SelectItem>
                <SelectItem value="raw">原始文本</SelectItem>
              </SelectContent>
            </Select>
            <div className="grid grid-cols-2 gap-2">
              <Input className="h-8 text-xs" aria-label="数值前缀" placeholder="前缀 如 ¥" value={config.valuePrefix || ''}
                onChange={e => updateConfig('valuePrefix', e.target.value)} />
              <Input className="h-8 text-xs" aria-label="数值后缀" placeholder="后缀 如 次" value={config.valueSuffix || ''}
                onChange={e => updateConfig('valueSuffix', e.target.value)} />
              <Input className="h-8 text-xs" aria-label="同比列" placeholder="同比列（去年同期值列）" value={config.yoyColumn || ''}
                onChange={e => updateConfig('yoyColumn', e.target.value)} />
              <Input className="h-8 text-xs" aria-label="环比列输入" placeholder="环比列（上期值列）" value={config.momColumn || ''}
                onChange={e => updateConfig('momColumn', e.target.value)} />
            </div>
          </div>
        )}
      </div>

      {/* 表值图（table_value）专属配置 */}
      {effectiveType === 'table_value' && (
        <>
          <Separator />
          <div className="space-y-3">
            <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">表格显示与列配置</div>
            <div className="space-y-1">
              <Label className="text-xs">每页行数</Label>
              <Select value={String(pageSizeOf(config))} onValueChange={v => updateConfig('pageSize', parseInt(v))}>
                <SelectTrigger aria-label="表格每页行数" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {TABLE_VALUE_PAGE_SIZES.map(n => <SelectItem key={n} value={String(n)}>{n} 行</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
            <div className="flex items-center gap-2">
              <Switch aria-label="显示序号列" checked={config.showIndex !== false} onCheckedChange={v => updateConfig('showIndex', v)} />
              <Label className="text-xs">显示序号列</Label>
            </div>
            <div className="flex items-center gap-2">
              <Switch aria-label="斑马纹行背景" checked={config.striped !== false} onCheckedChange={v => updateConfig('striped', v)} />
              <Label className="text-xs">斑马纹行背景</Label>
            </div>
            <div className="flex items-center gap-2">
              <Switch aria-label="启用分页条" checked={config.enablePagination !== false} onCheckedChange={v => updateConfig('enablePagination', v)} />
              <Label className="text-xs">显示分页条（仅非服务端真分页数据集）</Label>
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs">隐藏列（勾选后表格不展示）</Label>
              <div className="flex flex-wrap gap-1.5">
                {columnOptions.map(col => {
                  const hidden = hiddenColumnsOf(config).includes(col);
                  return <label key={col} className={`flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] ${hidden ? 'bg-muted text-muted-foreground line-through' : ''}`}>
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
              <Label className="text-xs">取值徽标（单元格值命中时显示药丸徽标）</Label>
              {rawCellBadges.map((raw, idx) => {
                const rule = { field: '', value: '', label: '', tone: 'blue', ...raw };
                return (
                  <div key={idx} className="space-y-1.5 rounded border p-2">
                    <div className="flex items-center gap-1.5">
                      <Select value={rule.field || undefined} onValueChange={v => patchListItem('cellBadges', rawCellBadges, idx, { field: v })}>
                        <SelectTrigger aria-label={`徽标列 ${idx}`} className="h-7 flex-1 text-xs"><SelectValue placeholder="选择列" /></SelectTrigger>
                        <SelectContent>{colOptionsWith(rule.field).map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}</SelectContent>
                      </Select>
                      <Select value={rule.tone || 'blue'} onValueChange={v => patchListItem('cellBadges', rawCellBadges, idx, { tone: v })}>
                        <SelectTrigger aria-label={`徽标颜色 ${idx}`} className="h-7 w-20 text-xs"><SelectValue /></SelectTrigger>
                        <SelectContent>{TONE_OPTIONS.map(t => <SelectItem key={t.value} value={t.value}>{t.label}</SelectItem>)}</SelectContent>
                      </Select>
                      <Button type="button" size="icon" variant="ghost" aria-label={`删除取值徽标 ${idx}`}
                        onClick={() => updateConfig('cellBadges', rawCellBadges.filter((_, i) => i !== idx))}>
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <Input aria-label={`徽标值 ${idx}`} className="h-7 flex-1 text-xs" placeholder="匹配值 如 critical"
                        value={String(rule.value ?? '')} onChange={e => patchListItem('cellBadges', rawCellBadges, idx, { value: e.target.value })} />
                      <Input aria-label={`徽标文案 ${idx}`} className="h-7 flex-1 text-xs" placeholder="显示文案"
                        value={String(rule.label ?? '')} onChange={e => patchListItem('cellBadges', rawCellBadges, idx, { label: e.target.value })} />
                    </div>
                  </div>
                );
              })}
              <Button type="button" variant="outline" size="sm" className="h-7 text-xs w-full"
                onClick={() => updateConfig('cellBadges', [...rawCellBadges, { field: columnOptions[0] || '', value: '', label: '标签', tone: 'blue' }])}>
                <Plus className="mr-1 h-3 w-3" />添加取值徽标
              </Button>
            </div>

            <div className="space-y-2">
              <Label className="text-xs">标记列徽标（标记列为真时在目标列旁附加徽标）</Label>
              {rawBadgeFlags.map((raw, idx) => {
                const rule: Record<string, any> = { field: '', label: '', tone: 'blue', targetField: '', ...raw };
                return (
                  <div key={idx} className="space-y-1.5 rounded border p-2">
                    <div className="flex items-center gap-1.5">
                      <Select value={rule.field || undefined} onValueChange={v => patchListItem('badgeFlagColumns', rawBadgeFlags, idx, { field: v })}>
                        <SelectTrigger aria-label={`标记列 ${idx}`} className="h-7 flex-1 text-xs"><SelectValue placeholder="标记列" /></SelectTrigger>
                        <SelectContent>{colOptionsWith(rule.field).map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}</SelectContent>
                      </Select>
                      <Select value={rule.targetField || NONE_COL} onValueChange={v => patchListItem('badgeFlagColumns', rawBadgeFlags, idx, { targetField: v === NONE_COL ? undefined : v })}>
                        <SelectTrigger aria-label={`标记目标列 ${idx}`} className="h-7 flex-1 text-xs"><SelectValue placeholder="目标列" /></SelectTrigger>
                        <SelectContent>
                          <SelectItem value={NONE_COL}>自身列</SelectItem>
                          {colOptionsWith(rule.targetField).map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                        </SelectContent>
                      </Select>
                      <Button type="button" size="icon" variant="ghost" aria-label={`删除标记徽标 ${idx}`}
                        onClick={() => updateConfig('badgeFlagColumns', rawBadgeFlags.filter((_, i) => i !== idx))}>
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <Input aria-label={`标记文案 ${idx}`} className="h-7 flex-1 text-xs" placeholder="徽标文案 如 New"
                        value={String(rule.label ?? '')} onChange={e => patchListItem('badgeFlagColumns', rawBadgeFlags, idx, { label: e.target.value })} />
                      <Select value={rule.tone || 'blue'} onValueChange={v => patchListItem('badgeFlagColumns', rawBadgeFlags, idx, { tone: v })}>
                        <SelectTrigger aria-label={`标记颜色 ${idx}`} className="h-7 w-20 text-xs"><SelectValue /></SelectTrigger>
                        <SelectContent>{TONE_OPTIONS.map(t => <SelectItem key={t.value} value={t.value}>{t.label}</SelectItem>)}</SelectContent>
                      </Select>
                    </div>
                  </div>
                );
              })}
              <Button type="button" variant="outline" size="sm" className="h-7 text-xs w-full"
                onClick={() => updateConfig('badgeFlagColumns', [...rawBadgeFlags, { field: columnOptions[0] || '', label: 'New', tone: 'blue' }])}>
                <Plus className="mr-1 h-3 w-3" />添加标记徽标
              </Button>
            </div>

            <div className="space-y-2">
              <Label className="text-xs">行过滤规则（前端对已返回行过滤）</Label>
              {rawRowFilters.map((raw, idx) => {
                const rule = { field: '', op: 'eq', value: '', ...raw };
                return (
                  <div key={idx} className="flex items-center gap-1.5">
                    <Select value={rule.field || undefined} onValueChange={v => patchListItem('filters', rawRowFilters, idx, { field: v })}>
                      <SelectTrigger aria-label={`过滤列 ${idx}`} className="h-7 flex-1 text-xs"><SelectValue placeholder="过滤列" /></SelectTrigger>
                      <SelectContent>{colOptionsWith(rule.field).map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}</SelectContent>
                    </Select>
                    <Select value={rule.op === 'neq' ? 'neq' : 'eq'} onValueChange={v => patchListItem('filters', rawRowFilters, idx, { op: v })}>
                      <SelectTrigger aria-label={`过滤条件 ${idx}`} className="h-7 w-16 text-xs"><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value="eq">等于</SelectItem>
                        <SelectItem value="neq">不等</SelectItem>
                      </SelectContent>
                    </Select>
                    <Input aria-label={`过滤值 ${idx}`} className="h-7 w-20 text-xs" value={String(rule.value ?? '')}
                      onChange={e => patchListItem('filters', rawRowFilters, idx, { value: e.target.value })} />
                    <Button type="button" size="icon" variant="ghost" aria-label={`删除行过滤 ${idx}`}
                      onClick={() => updateConfig('filters', rawRowFilters.filter((_, i) => i !== idx))}>
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                );
              })}
              <Button type="button" variant="outline" size="sm" className="h-7 text-xs w-full"
                onClick={() => updateConfig('filters', [...rawRowFilters, { field: columnOptions[0] || '', op: 'eq', value: '1' }])}>
                <Plus className="mr-1 h-3 w-3" />添加行过滤
              </Button>
            </div>
          </div>

          <Separator />
          <div className="space-y-3">
            <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider flex items-center gap-1">
              <Link className="h-3 w-3" />钻透链接
            </div>
            {(config.links || []).map((link: any, idx: number) => (
              <div key={idx} className="border rounded-md p-2.5 space-y-2">
                <div className="flex items-center justify-between">
                  <Badge variant="outline">链接 {idx + 1}</Badge>
                  <Button variant="ghost" size="sm" aria-label={`删除钻透链接 ${idx}`}
                    onClick={() => updateConfig('links', (config.links || []).filter((_: any, i: number) => i !== idx))}>
                    <Trash2 className="h-3.5 w-3.5" />
                  </Button>
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">触发列</Label>
                  <Select value={link.column || ''} onValueChange={v => {
                    const next = [...(config.links || [])]; next[idx] = { ...next[idx], column: v }; updateConfig('links', next);
                  }}>
                    <SelectTrigger aria-label={`钻透列 ${idx}`} className="h-7 text-xs"><SelectValue placeholder="选择列" /></SelectTrigger>
                    <SelectContent>{columnOptions.map(c => <SelectItem key={c} value={c}>{c}</SelectItem>)}</SelectContent>
                  </Select>
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">目标页面（看板）</Label>
                  <Select value={String(link.target_page_id || '')} onValueChange={v => {
                    const next = [...(config.links || [])]; next[idx] = { ...next[idx], target_page_id: Number(v) }; updateConfig('links', next);
                  }}>
                    <SelectTrigger aria-label={`目标看板 ${idx}`} className="h-7 text-xs"><SelectValue placeholder="选择目标看板" /></SelectTrigger>
                    <SelectContent>{dashboardsList.map((d: any) => <SelectItem key={d.id} value={String(d.id)}>{d.name}</SelectItem>)}</SelectContent>
                  </Select>
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">打开方式</Label>
                  <Select value={link.open_mode || 'modal'} onValueChange={v => {
                    const next = [...(config.links || [])]; next[idx] = { ...next[idx], open_mode: v }; updateConfig('links', next);
                  }}>
                    <SelectTrigger aria-label={`打开方式 ${idx}`} className="h-7 text-xs"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="modal">弹窗打开</SelectItem>
                      <SelectItem value="new_page">新页面打开</SelectItem>
                      <SelectItem value="same_page">当前页跳转</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1">
                  <Label className="text-xs">参数映射（目标参数名=源列名，每行一个）</Label>
                  <Textarea className="h-14 text-xs font-mono" placeholder={'region=region\ndate=dt'}
                    value={Object.entries(link.param_mapping || {}).map(([k, v]) => `${k}=${v}`).join('\n')}
                    onChange={e => {
                      const mapping: Record<string, string> = {};
                      e.target.value.split('\n').forEach(line => {
                        const [k, v] = line.split('=').map(s => s.trim());
                        if (k && v) mapping[k] = v;
                      });
                      const next = [...(config.links || [])]; next[idx] = { ...next[idx], param_mapping: mapping }; updateConfig('links', next);
                    }} />
                </div>
              </div>
            ))}
            <Button variant="outline" size="sm" className="w-full h-7 text-xs"
              onClick={() => updateConfig('links', [...(config.links || []), { column: '', target_page_id: 0, open_mode: 'modal', param_mapping: {} }])}>
              <Plus className="h-3.5 w-3.5 mr-1" />添加钻透链接
            </Button>
          </div>
        </>
      )}

      <Separator />

      {/* 时间聚合（原高级配置活配置，真实消费于 processedData） */}
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <Switch aria-label="开启时间聚合" checked={config.enableTimeAgg || false} onCheckedChange={v => updateConfig('enableTimeAgg', v)} />
          <Label className="text-xs font-medium">时间聚合（按粒度汇总数值列）</Label>
        </div>
        {config.enableTimeAgg && (
          <div className="grid grid-cols-2 gap-2 pl-1">
            <div className="space-y-1">
              <Label className="text-[11px] font-normal">时间粒度</Label>
              <Select value={config.timeGranularity || 'auto'} onValueChange={v => updateConfig('timeGranularity', v)}>
                <SelectTrigger aria-label="时间粒度" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="auto">自动</SelectItem>
                  <SelectItem value="hour">小时</SelectItem>
                  <SelectItem value="day">天</SelectItem>
                  <SelectItem value="week">周</SelectItem>
                  <SelectItem value="month">月</SelectItem>
                  <SelectItem value="year">年</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1">
              <Label className="text-[11px] font-normal">聚合方式</Label>
              <Select value={config.aggMethod || 'sum'} onValueChange={v => updateConfig('aggMethod', v)}>
                <SelectTrigger aria-label="聚合方式" className="h-8 text-xs"><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="sum">求和</SelectItem>
                  <SelectItem value="avg">均值</SelectItem>
                  <SelectItem value="max">最大</SelectItem>
                  <SelectItem value="min">最小</SelectItem>
                  <SelectItem value="count">计数</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
        )}
      </div>
      <p className="text-[10px] text-muted-foreground">
        当前类型：{CHART_TYPES.find(t => t.value === effectiveType)?.label || effectiveType}；所有修改实时进入草稿，点顶部「保存」统一写库。
      </p>
    </div>
  );
}
